"""AgentTransfer phase 2 command line.

Commands:
  preview  Build a preview snapshot and its drift fingerprint.
  export   Recompute the snapshot, compare with the preview, then write a
           verified `.agenttransfer` ZIP via a temporary file.
  inspect  Read-only bundle validation and card summary.
  apply    Validate read-only, check repository identity, then either use the
           existing checkout or create an isolated `git worktree`, restore the
           three layers, verify each layer and extract readable materials.
  publish  Write app/assets/phase2.js from the real bundle/receive reports.

Examples:
  python tools/agenttransfer.py preview --repo sample/lab-booking ^
      --handoff sample/lab-booking-handoff/handoff.json ^
      --out sample/lab-booking-handoff/preview.json

  python tools/agenttransfer.py export --repo sample/lab-booking ^
      --handoff sample/lab-booking-handoff/handoff.json ^
      --preview sample/lab-booking-handoff/preview.json ^
      --confirm sha256:... --target dist/lab-booking.agenttransfer ^
      --info dist/bundle-info.json

  python tools/agenttransfer.py inspect dist/lab-booking.agenttransfer

  python tools/agenttransfer.py apply dist/lab-booking.agenttransfer ^
      --repo sample/lab-booking-b --workspace-root sample/agenttransfer-workspaces
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

import missing_view as mv

from at_common import (
    GitError,
    build_snapshot,
    canonical_json,
    commit_exists,
    ensure_parent,
    git_ok,
    now_iso,
    partition_frozen_tests,
    patch_metadata,
    read_untracked_files,
    render_evidence_md,
    render_handoff_md,
    render_instructions_md,
    repo_info,
    rmtree,
    run_git,
    safe_rel_path,
    selected_session_refs,
    selection_summary,
    sha256_bytes,
    sha256_file,
    status_sets,
    tagged_digest,
    verify_scene_against_handoff,
    write_atomic,
)

ROOT = Path(__file__).resolve().parent.parent
SCHEMA = ROOT / "schema" / "handoff.v0.schema.json"
BUNDLE_SCHEMA = ROOT / "schema" / "bundle.v0.schema.json"

BUNDLE_FORMAT = "agenttransfer.bundle"
BUNDLE_VERSION = "v0"
GENERATOR = {"name": "AgentTransfer", "version": "0.2.0-phase2"}
REQUIRED_BUNDLE_ENTRIES = (
    "manifest.json",
    "handoff.json",
    "patches/staged.patch",
    "patches/unstaged.patch",
    "schema/handoff.v0.schema.json",
    "schema/bundle.v0.schema.json",
)
LIMITS = {
    "max_entries": 2048,
    "max_total_bytes": 200 * 1024 * 1024,
    "max_file_bytes": 50 * 1024 * 1024,
}
MAX_COMPRESSION_RATIO = 200


class BundleError(RuntimeError):
    """A bundle failed validation."""


class ApplyError(RuntimeError):
    """Restoring the handoff scene failed; only artifacts created by this call are cleaned."""


def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def dump_json(obj) -> bytes:
    return (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _validate_doc(document: dict, schema_path: Path, label: str) -> None:
    """Validate with jsonschema when available, otherwise the stdlib fallback."""
    schema = load_json(schema_path)
    try:
        import jsonschema
    except ImportError:
        from mini_schema import SchemaValidationError, validate

        try:
            validate(document, schema)
        except SchemaValidationError as exc:
            raise BundleError(f"{label} 未通过 Schema 校验: {exc}") from exc
        return
    try:
        jsonschema.Draft202012Validator(schema).validate(document)
    except jsonschema.ValidationError as exc:
        raise BundleError(f"{label} 未通过 Schema 校验: {exc.message}") from exc


def validate_handoff_doc(handoff: dict) -> None:
    _validate_doc(handoff, SCHEMA, "handoff.json")


def validate_manifest_doc(manifest: dict) -> None:
    _validate_doc(manifest, BUNDLE_SCHEMA, "manifest.json")


# ---------------------------------------------------------------------------
# Bundle reading / validation (strictly read-only)
# ---------------------------------------------------------------------------


def _check_member(info: zipfile.ZipInfo) -> None:
    name = info.filename
    if not safe_rel_path(name):
        raise BundleError(f"ZIP 条目路径不安全: {name!r}")
    if info.is_dir():
        raise BundleError(f"ZIP 不应包含目录条目: {name!r}")
    mode = (info.external_attr >> 16) & 0o170000
    if mode == 0o120000:
        raise BundleError(f"ZIP 包含符号链接: {name!r}")
    if info.flag_bits & 0x1:
        raise BundleError(f"ZIP 条目被加密: {name!r}")
    if info.file_size > LIMITS["max_file_bytes"]:
        raise BundleError(f"ZIP 单文件超过上限: {name!r} ({info.file_size} bytes)")
    if info.file_size and info.compress_size == 0:
        raise BundleError(f"ZIP 条目压缩大小异常: {name!r}")
    if info.compress_size and info.file_size / max(info.compress_size, 1) > MAX_COMPRESSION_RATIO:
        raise BundleError(f"ZIP 条目压缩比异常: {name!r}")


def read_bundle(path: Path) -> dict:
    path = path.resolve()
    if not path.exists():
        raise BundleError(f"交接文件不存在: {path}")
    if path.stat().st_size > LIMITS["max_total_bytes"] + 10 * 1024 * 1024:
        raise BundleError("交接文件本身超过大小上限")
    try:
        zf = zipfile.ZipFile(path, "r")
    except zipfile.BadZipFile as exc:
        raise BundleError("不是有效的 .agenttransfer ZIP 文件") from exc
    with zf:
        infos = zf.infolist()
        if len(infos) > LIMITS["max_entries"]:
            raise BundleError(f"ZIP 条目数超过上限: {len(infos)}")
        names: list[str] = []
        total = 0
        for info in infos:
            _check_member(info)
            if info.filename in names:
                raise BundleError(f"ZIP 含重复条目: {info.filename!r}")
            names.append(info.filename)
            total += info.file_size
            if total > LIMITS["max_total_bytes"]:
                raise BundleError("ZIP 解压后总大小超过上限")
        missing_required = [name for name in REQUIRED_BUNDLE_ENTRIES if name not in names]
        if missing_required:
            raise BundleError("交接包缺少必需条目: " + "、".join(missing_required))
        files = {}
        for name in names:
            try:
                files[name] = zf.read(name)
            except (zipfile.BadZipFile, RuntimeError, OSError) as exc:
                raise BundleError(f"ZIP 条目读取失败: {name!r}") from exc

    try:
        manifest = json.loads(files["manifest.json"].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BundleError("manifest.json 不是有效的 UTF-8 JSON") from exc
    validate_manifest_doc(manifest)
    manifest_files = manifest["files"]
    listed = [item["path"] for item in manifest_files]
    if len(set(listed)) != len(listed):
        raise BundleError("manifest.json 含重复文件条目")
    if "manifest.json" in listed:
        raise BundleError("manifest.json 不应列出自身")
    expected_entries = set(listed) | {"manifest.json"}
    if set(names) != expected_entries:
        missing = sorted(expected_entries - set(names))
        extra = sorted(set(names) - expected_entries)
        raise BundleError(f"ZIP 条目与 manifest 不一致；缺 {missing}，多 {extra}")
    if manifest["file_count"] != len(manifest_files):
        raise BundleError("manifest.file_count 与 files 数量不一致")
    if tagged_digest(manifest_files) != manifest["digest"]:
        raise BundleError("manifest.digest 校验失败")
    for item in manifest_files:
        data = files[item["path"]]
        if len(data) != item["bytes"] or sha256_bytes(data) != item["sha256"]:
            raise BundleError(f"文件哈希或大小不一致: {item['path']}")

    try:
        handoff = json.loads(files["handoff.json"].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BundleError("handoff.json 不是有效的 UTF-8 JSON") from exc
    validate_handoff_doc(handoff)
    if manifest["handoff_id"] != handoff["handoff_id"]:
        raise BundleError("manifest 与 handoff 的 handoff_id 不一致")
    if manifest["handoff_sha256"] != sha256_bytes(files["handoff.json"]):
        raise BundleError("handoff.json 哈希与 manifest 不一致")

    scene = handoff["git_scene"]
    staged = files["patches/staged.patch"]
    unstaged = files["patches/unstaged.patch"]
    if sha256_bytes(staged) != scene["staged"]["patch_sha256"]:
        raise BundleError("暂存补丁与 handoff 声明不一致")
    if sha256_bytes(unstaged) != scene["unstaged"]["patch_sha256"]:
        raise BundleError("未暂存补丁与 handoff 声明不一致")

    selected = []
    for row in scene["untracked"]["files"]:
        if not row.get("selected"):
            continue
        ref = "selected-files/" + row["path"]
        if ref not in files:
            raise BundleError(f"缺少选中新文件: {ref}")
        data = files[ref]
        if sha256_bytes(data) != row["sha256"] or len(data) != row["bytes"]:
            raise BundleError(f"选中新文件哈希不一致: {row['path']}")
        selected.append({"path": row["path"], "data": data})

    root = scene["repository"].get("root_commit_sha")
    snapshot = build_snapshot(handoff, staged, unstaged, selected, root)
    if snapshot["fingerprint"] != manifest["snapshot_fingerprint"]:
        raise BundleError("快照指纹与包内材料不一致")
    embedded = scene.get("snapshot", {}).get("fingerprint")
    if embedded and embedded != snapshot["fingerprint"]:
        raise BundleError("handoff.git_scene.snapshot 与包内材料不一致")

    return {
        "path": path,
        "bytes": path.stat().st_size,
        "sha256": sha256_file(path),
        "manifest": manifest,
        "handoff": handoff,
        "files": files,
        "snapshot": snapshot,
        "staged_patch": staged,
        "unstaged_patch": unstaged,
        "selected_files": selected,
    }


def bundle_summary(bundle: dict) -> dict:
    handoff = bundle["handoff"]
    scene = handoff["git_scene"]
    rules = handoff["rules"]
    return {
        "path": str(bundle["path"]),
        "bytes": bundle["bytes"],
        "sha256": bundle["sha256"],
        "handoff_id": handoff["handoff_id"],
        "project": handoff["source_and_scope"]["project"]["display_name"],
        "task": handoff["current_task"]["title"],
        "baseline": scene["baseline_commit"]["sha"],
        "baseline_short": scene["baseline_commit"]["short_sha"],
        "root_commit_sha": scene["repository"].get("root_commit_sha"),
        "snapshot_fingerprint": bundle["manifest"]["snapshot_fingerprint"],
        "sessions": selection_summary(handoff),
        "rule_counts": {
            status: sum(1 for rule in rules if rule["status"] == status)
            for status in ("active", "superseded", "abandoned", "unresolved")
        },
        "staged_files": scene["staged"]["file_count"],
        "unstaged_files": scene["unstaged"]["file_count"],
        "selected_new_files": sum(1 for row in scene["untracked"]["files"] if row.get("selected")),
        "frozen_tests": handoff["current_task"].get("frozen_tests", []),
        "verification": [c["command"] for c in handoff["current_task"]["verification"]["commands"]],
    }


# ---------------------------------------------------------------------------
# Preview
# ---------------------------------------------------------------------------


def collect_snapshot(repo: Path, handoff: dict, handoff_path: Path, strict: bool = True) -> dict:
    errors = verify_scene_against_handoff(repo, handoff)
    if errors and strict:
        raise BundleError("当前仓库与 handoff 不一致：\n- " + "\n- ".join(errors))
    staged_patch, staged_rows = patch_metadata(repo, cached=True)
    unstaged_patch, unstaged_rows = patch_metadata(repo, cached=False)
    selected, excluded = read_untracked_files(repo, handoff)
    info = repo_info(repo)
    snapshot = build_snapshot(handoff, staged_patch, unstaged_patch, selected, info["root_commit_sha"])
    embedded = handoff["git_scene"].get("snapshot", {}).get("fingerprint")
    if embedded and embedded != snapshot["fingerprint"] and strict:
        raise BundleError("handoff 内嵌快照指纹已过期；请先运行 tools/build_sample.py")
    return {
        "handoff": handoff,
        "handoff_path": handoff_path,
        "info": info,
        "staged_patch": staged_patch,
        "staged_rows": staged_rows,
        "unstaged_patch": unstaged_patch,
        "unstaged_rows": unstaged_rows,
        "selected": selected,
        "excluded": excluded,
        "scene_errors": errors,
        "snapshot": snapshot,
    }


def cmd_preview(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    handoff_path = Path(args.handoff).resolve()
    handoff = load_json(handoff_path)
    validate_handoff_doc(handoff)
    data = collect_snapshot(repo, handoff, handoff_path)

    risks = []
    staged_paths = {row["path"] for row in data["staged_rows"]}
    unstaged_paths = {row["path"] for row in data["unstaged_rows"]}
    both = sorted(staged_paths & unstaged_paths)
    if both:
        risks.append("同文件部分暂存：" + "、".join(both) + "；必须先 --index 再应用未暂存补丁。")
    exotic = [
        row["path"]
        for row in data["staged_rows"] + data["unstaged_rows"]
        if row.get("is_chinese_path")
    ]
    exotic += [item["path"] for item in data["selected"] if any(ord(ch) > 127 for ch in item["path"])]
    if exotic:
        risks.append("中文/非 ASCII 路径：" + "、".join(sorted(set(exotic))) + "；导出与恢复必须禁用路径引号转义。")
    binary = [item["path"] for item in data["selected"] if b"\x00" in item["data"]]
    if binary:
        risks.append("二进制选中文件：" + "、".join(binary) + "；按原始字节保存与校验。")
    excluded_paths = [item["path"] for item in data["excluded"]]
    if excluded_paths:
        risks.append("未选中的新文件不会进入交接包：" + "、".join(excluded_paths))

    preview = {
        "preview_version": "agenttransfer.preview.v0",
        "generated_at": now_iso(),
        "handoff_id": handoff["handoff_id"],
        "handoff_path": str(handoff_path),
        "handoff_sha256": sha256_file(handoff_path),
        "project": {
            "project_key": handoff["source_and_scope"]["project"]["project_key"],
            "display_name": handoff["source_and_scope"]["project"]["display_name"],
            "identity": handoff["source_and_scope"]["project"]["identity"]["value"],
        },
        "repository": {
            "toplevel": str(data["info"]["toplevel"]),
            "branch": data["info"]["branch"],
            "head": data["info"]["head"],
            "root_commits": data["info"]["root_commits"],
            "remote": data["info"]["remote"],
            "remote_normalized": data["info"]["remote_normalized"],
        },
        "baseline": handoff["git_scene"]["baseline_commit"],
        "staged": {
            "files": data["staged_rows"],
            "patch_bytes": len(data["staged_patch"]),
            "patch_sha256": sha256_bytes(data["staged_patch"]),
            "patch_ref": handoff["git_scene"]["staged"]["patch_ref"],
        },
        "unstaged": {
            "files": data["unstaged_rows"],
            "patch_bytes": len(data["unstaged_patch"]),
            "patch_sha256": sha256_bytes(data["unstaged_patch"]),
            "patch_ref": handoff["git_scene"]["unstaged"]["patch_ref"],
        },
        "selected_files": [
            {"path": item["path"], "bytes": len(item["data"]), "sha256": sha256_bytes(item["data"])}
            for item in data["selected"]
        ],
        "excluded_files": [
            {
                "path": item["path"],
                "bytes": len(item["data"]),
                "sha256": sha256_bytes(item["data"]),
                "reason": next(
                    (
                        row.get("excluded_reason", "未选中")
                        for row in handoff["git_scene"]["untracked"]["files"]
                        if row["path"] == item["path"]
                    ),
                    "未选中",
                ),
            }
            for item in data["excluded"]
        ],
        "selected_sessions": selected_session_refs(handoff),
        "selection_summary": selection_summary(handoff),
        "snapshot": {
            "fingerprint": data["snapshot"]["fingerprint"],
            "computed_at": data["snapshot"]["computed_at"],
            "covers": data["snapshot"]["covers"],
        },
        "risks": risks,
    }
    out = Path(args.out).resolve()
    write_atomic(out, dump_json(preview))

    print("PREVIEW OK")
    print("handoff     ", preview["handoff_id"])
    print("baseline    ", preview["baseline"]["short_sha"], preview["baseline"]["subject"])
    print("root commit ", (preview["repository"]["root_commits"] or ["未记录"])[0])
    print("staged      ", len(preview["staged"]["files"]), "files", preview["staged"]["patch_sha256"][:16] + "…")
    print("unstaged    ", len(preview["unstaged"]["files"]), "files", preview["unstaged"]["patch_sha256"][:16] + "…")
    print("new files   ", len(preview["selected_files"]), "selected;", len(preview["excluded_files"]), "excluded")
    print("sessions    ", preview["selection_summary"])
    print("snapshot    ", preview["snapshot"]["fingerprint"])
    for risk in risks:
        print("risk        ", risk)
    print("wrote       ", out)
    print()
    print("确认导出：python tools/agenttransfer.py export --repo <repo> --handoff <handoff.json> "
          f"--preview {out} --confirm {preview['snapshot']['fingerprint']} --target <file.agenttransfer>")
    return 0


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------


def _role_for(path: str) -> str:
    if path == "handoff.json":
        return "handoff_card"
    if path.startswith("schema/"):
        return "schema"
    if path.startswith("patches/"):
        return "git_patch"
    if path.startswith("selected-files/"):
        return "selected_file"
    return "other"


def write_bundle_zip(target: Path, entries: dict[str, bytes]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for name in sorted(entries):
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            zf.writestr(info, entries[name])


def cmd_export(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    handoff_path = Path(args.handoff).resolve()
    preview_path = Path(args.preview).resolve()
    handoff = load_json(handoff_path)
    validate_handoff_doc(handoff)
    preview = load_json(preview_path)
    data = collect_snapshot(repo, handoff, handoff_path, strict=False)

    problems = []
    if preview.get("snapshot", {}).get("fingerprint") != data["snapshot"]["fingerprint"]:
        problems.append("预览快照指纹与当前现场不一致（材料在预览后发生了变化）")
        old_basis = preview.get("snapshot", {}).get("fingerprint")
        problems.append(f"  预览：{old_basis}")
        problems.append(f"  当前：{data['snapshot']['fingerprint']}")
    if preview.get("handoff_sha256") != sha256_file(handoff_path):
        problems.append("handoff.json 在预览后发生了变化")
    if problems:
        print("EXPORT REFUSED：旧预览已失效，请重新准备。")
        for item in problems:
            print("  " + item)
        return 2
    if data["scene_errors"]:
        print("EXPORT REFUSED：handoff 声明的 Git 现场与当前仓库不一致。")
        for item in data["scene_errors"]:
            print("  " + item)
        return 2
    embedded = handoff["git_scene"].get("snapshot", {}).get("fingerprint")
    if embedded and embedded != data["snapshot"]["fingerprint"]:
        print("EXPORT REFUSED：handoff 内嵌快照指纹已过期；请先运行 tools/build_sample.py。")
        return 2
    if args.confirm != data["snapshot"]["fingerprint"]:
        print("EXPORT REFUSED：--confirm 与当前快照指纹不一致。")
        print("  confirm:", args.confirm)
        print("  current:", data["snapshot"]["fingerprint"])
        return 2

    entries: dict[str, bytes] = {
        "handoff.json": handoff_path.read_bytes(),
        "schema/handoff.v0.schema.json": SCHEMA.read_bytes(),
        "schema/bundle.v0.schema.json": BUNDLE_SCHEMA.read_bytes(),
        "patches/staged.patch": data["staged_patch"],
        "patches/unstaged.patch": data["unstaged_patch"],
    }
    for item in data["selected"]:
        entries["selected-files/" + item["path"]] = item["data"]

    for name in entries:
        if not safe_rel_path(name):
            raise BundleError(f"导出路径不安全: {name!r}")

    handoff_bytes = entries["handoff.json"]
    manifest_files = [
        {
            "path": name,
            "role": _role_for(name),
            "bytes": len(payload),
            "sha256": sha256_bytes(payload),
        }
        for name, payload in entries.items()
    ]
    manifest_files.sort(key=lambda item: item["path"])
    manifest = {
        "format": BUNDLE_FORMAT,
        "format_version": BUNDLE_VERSION,
        "handoff_id": handoff["handoff_id"],
        "created_at": now_iso(),
        "generator": GENERATOR,
        "snapshot_fingerprint": data["snapshot"]["fingerprint"],
        "handoff_sha256": sha256_bytes(handoff_bytes),
        "files": manifest_files,
        "file_count": len(manifest_files),
        "digest": tagged_digest(manifest_files),
        "limits": LIMITS,
        "notes": [
            "补丁使用 core.quotepath=false 与 --binary 生成，保留中文/空格路径和原始字节。",
            "选中新文件只包含 selected=true 的条目；排除文件不在包内。",
            "manifest.json 是包根清单，不列出自身。",
        ],
    }
    validate_manifest_doc(manifest)
    entries["manifest.json"] = dump_json(manifest)

    target = Path(args.target).resolve()
    temp = target.with_name(target.name + f".tmp-{os.getpid()}")
    if temp.exists():
        temp.unlink()
    try:
        write_bundle_zip(temp, entries)
        # Re-read and validate the actual temporary artifact before publishing.
        check = read_bundle(temp)
        if check["manifest"]["snapshot_fingerprint"] != data["snapshot"]["fingerprint"]:
            raise BundleError("临时包快照指纹回读不一致")
        if check["manifest"]["handoff_sha256"] != sha256_bytes(handoff_bytes):
            raise BundleError("临时包 handoff 哈希回读不一致")
        os.replace(temp, target)
    except Exception:
        if temp.exists():
            temp.unlink()
        raise

    info = {
        "format": BUNDLE_FORMAT,
        "format_version": BUNDLE_VERSION,
        "path": str(target),
        "bytes": target.stat().st_size,
        "sha256": sha256_file(target),
        "snapshot_fingerprint": data["snapshot"]["fingerprint"],
        "handoff_id": handoff["handoff_id"],
        "handoff_sha256": sha256_bytes(handoff_bytes),
        "exported_at": now_iso(),
        "preview_path": str(preview_path),
        "project": preview["project"],
        "baseline": preview["baseline"],
        "staged": {
            "files": [row["path"] for row in preview["staged"]["files"]],
            "patch_sha256": preview["staged"]["patch_sha256"],
        },
        "unstaged": {
            "files": [row["path"] for row in preview["unstaged"]["files"]],
            "patch_sha256": preview["unstaged"]["patch_sha256"],
        },
        "selected_files": preview["selected_files"],
        "excluded_files": preview["excluded_files"],
        "selected_sessions": preview["selected_sessions"],
        "selection_summary": preview["selection_summary"],
        "manifest_digest": manifest["digest"],
    }
    if args.info:
        write_atomic(Path(args.info).resolve(), dump_json(info))

    print("EXPORT OK")
    print("file        ", target)
    print("bytes       ", info["bytes"])
    print("sha256      ", info["sha256"])
    print("snapshot    ", info["snapshot_fingerprint"])
    print("manifest    ", manifest["digest"])
    print("verified    临时包重读校验通过后才替换目标文件")
    if args.info:
        print("info        ", Path(args.info).resolve())
    return 0


# ---------------------------------------------------------------------------
# Inspect
# ---------------------------------------------------------------------------


def cmd_inspect(args: argparse.Namespace) -> int:
    bundle = read_bundle(Path(args.bundle))
    summary = bundle_summary(bundle)
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    handoff = bundle["handoff"]
    task = handoff["current_task"]
    print("BUNDLE OK（只读）")
    print("file        ", summary["path"])
    print("bytes       ", summary["bytes"])
    print("sha256      ", summary["sha256"])
    print("handoff_id  ", summary["handoff_id"])
    print("project     ", summary["project"])
    print("task        ", summary["task"])
    print("baseline    ", summary["baseline_short"], handoff["git_scene"]["baseline_commit"]["subject"])
    print("root commit ", summary["root_commit_sha"])
    print("snapshot    ", summary["snapshot_fingerprint"])
    print("sessions    ", summary["sessions"])
    print("rules       ", summary["rule_counts"])
    print("git scene   ", f"staged={summary['staged_files']}", f"unstaged={summary['unstaged_files']}",
          f"selected_new={summary['selected_new_files']}")
    print("frozen      ", ", ".join(summary["frozen_tests"]) or "(none)")
    print("verify      ", "; ".join(summary["verification"]))
    print("remaining   ", "; ".join(task["remaining"]))
    return 0


# ---------------------------------------------------------------------------
# Apply
# ---------------------------------------------------------------------------


def check_identity(repo: Path, handoff: dict, info: dict) -> dict:
    scene = handoff["git_scene"]
    source_root = scene["repository"].get("root_commit_sha")
    baseline = scene["baseline_commit"]["sha"]
    local_roots = info["root_commits"]
    if source_root:
        root_match = source_root in local_roots
    else:
        root_match = None
    baseline_present = commit_exists(repo, baseline)
    source_remote = scene["repository"].get("remote_normalized")
    local_remote = info["remote_normalized"]
    if source_remote and local_remote:
        remote_match = source_remote == local_remote
    else:
        remote_match = None
    if root_match is False:
        result = "wrong_repository"
    elif not baseline_present:
        result = "baseline_missing"
    else:
        result = "verified"
    return {
        "source_root_commit": source_root,
        "source_baseline": baseline,
        "local_root_commits": local_roots,
        "local_head": info["head"],
        "root_match": root_match,
        "baseline_present": baseline_present,
        "source_remote_normalized": source_remote,
        "local_remote_normalized": local_remote,
        "remote_match": remote_match,
        "result": result,
    }


def compare_scene_exact(repo: Path, handoff: dict, bundle: dict) -> list[str]:
    diffs = []
    scene = handoff["git_scene"]
    info = repo_info(repo)
    if info["head"] != scene["baseline_commit"]["sha"]:
        diffs.append(f"HEAD {info['head'][:12]} != 基线 {scene['baseline_commit']['short_sha']}")
    status = status_sets(repo)
    expected_staged = sorted(row["path"] for row in scene["staged"]["files"])
    expected_unstaged = sorted(row["path"] for row in scene["unstaged"]["files"])
    expected_untracked = sorted(
        row["path"] for row in scene["untracked"]["files"] if row.get("selected")
    )
    if status["staged"] != expected_staged:
        diffs.append(f"暂存文件不一致: 本地 {status['staged']} / handoff {expected_staged}")
    if status["unstaged"] != expected_unstaged:
        diffs.append(f"未暂存文件不一致: 本地 {status['unstaged']} / handoff {expected_unstaged}")
    if status["untracked"] != expected_untracked:
        diffs.append(f"未跟踪文件不一致: 本地 {status['untracked']} / handoff {expected_untracked}")
    staged_patch, _ = patch_metadata(repo, cached=True)
    unstaged_patch, _ = patch_metadata(repo, cached=False)
    if staged_patch != bundle["staged_patch"]:
        diffs.append("暂存补丁字节不一致")
    if unstaged_patch != bundle["unstaged_patch"]:
        diffs.append("未暂存补丁字节不一致")
    for item in bundle["selected_files"]:
        path = repo / item["path"]
        if not path.exists():
            diffs.append(f"选中新文件不存在: {item['path']}")
        elif path.read_bytes() != item["data"]:
            diffs.append(f"选中新文件内容不一致: {item['path']}")
        elif not git_untracked(repo, item["path"]):
            diffs.append(f"选中新文件不是未跟踪状态: {item['path']}")
    return diffs


def git_untracked(repo: Path, rel: str) -> bool:
    status = status_sets(repo)
    return rel in status["untracked"]


def worktree_registered(repo: Path, path: Path) -> bool:
    out = str(run_git(repo, "worktree", "list", "--porcelain"))
    target = str(path.resolve()).lower()
    for line in out.splitlines():
        if line.startswith("worktree "):
            candidate = line[len("worktree "):].strip()
            try:
                if str(Path(candidate).resolve()).lower() == target:
                    return True
            except OSError:
                continue
    return False


def cleanup_worktree(repo: Path, worktree: Path) -> None:
    if worktree.exists():
        try:
            run_git(repo, "worktree", "remove", "--force", str(worktree), check=False)
        except Exception:
            pass
        try:
            run_git(repo, "worktree", "prune", check=False)
        except Exception:
            pass
        if worktree.exists():
            rmtree(worktree)


def cleanup_created_worktree(repo: Path, worktree: Path) -> bool:
    """Remove only a worktree this call created and that is still registered.

    A pre-existing or unregistered directory is never deleted. The caller must
    pass only the path it created successfully in this invocation.
    """
    if not worktree.exists():
        return True
    if not worktree_registered(repo, worktree):
        return False
    cleanup_worktree(repo, worktree)
    return not worktree.exists()


def _same_path(left: str | Path | None, right: str | Path) -> bool:
    if not left:
        return False
    try:
        return Path(left).resolve() == Path(right).resolve()
    except OSError:
        return False


def workspace_progress(workspace: Path, baseline: str) -> dict:
    head = ""
    try:
        head = str(run_git(workspace, "rev-parse", "HEAD")).strip()
    except GitError:
        pass
    status = status_sets(workspace) if head else {"staged": [], "unstaged": [], "untracked": [], "entries": []}
    ahead = 0
    if head and head != baseline:
        try:
            ahead = int(str(run_git(workspace, "rev-list", "--count", f"{baseline}..HEAD")).strip() or 0)
        except (GitError, ValueError):
            ahead = 0
    return {
        "head": head,
        "commits_ahead": ahead,
        "staged": status["staged"],
        "unstaged": status["unstaged"],
        "untracked": status["untracked"],
        "has_progress": bool(ahead or status["staged"] or status["unstaged"] or status["untracked"]),
    }


def verify_existing_workspace(
    bundle: dict,
    handoff: dict,
    repo: Path,
    worktree: Path,
    materials: Path,
    report_path: Path,
    identity: dict,
) -> dict:
    """Verify ownership of a target that already exists. Read-only."""
    if not report_path.is_file():
        return {"result": "missing_report", "reason": "目标目录已存在，但没有 receive-report.json。"}
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {"result": "bad_report", "reason": f"receive-report.json 无法读取: {exc}"}
    if not isinstance(report, dict) or report.get("result") != "success":
        return {"result": "bad_report", "reason": "receive-report.json 不是成功报告。"}
    if report.get("handoff_id") != handoff["handoff_id"]:
        return {"result": "other_handoff", "reason": "报告中的 handoff_id 与当前包不同。"}
    bundle_sha = (report.get("bundle") or {}).get("sha256")
    if bundle_sha != bundle["sha256"]:
        return {
            "result": "other_bundle",
            "reason": f"同一交接 ID 对应的包摘要不同：报告 {str(bundle_sha)[:12]}… / 当前 {bundle['sha256'][:12]}…",
        }
    scene = report.get("scene") or {}
    decision = scene.get("decision")
    if decision not in ("worktree", "existing"):
        return {"result": "bad_report", "reason": "报告缺少可识别的恢复模式（scene.decision）。"}
    expected_workspace = worktree if decision == "worktree" else repo
    recorded_workspace = scene.get("workspace")
    next_info = report.get("next") or {}
    if not _same_path(recorded_workspace, expected_workspace):
        return {
            "result": "path_mismatch",
            "reason": f"报告记录的工作区 {recorded_workspace!r} 与预期 {str(expected_workspace)!r} 不一致。",
        }
    if not _same_path(next_info.get("open_directory"), expected_workspace):
        return {"result": "old_report", "reason": "报告缺少 next.open_directory 或路径不一致；按旧报告保守停止。"}
    if decision == "worktree":
        if not worktree.exists():
            return {"result": "missing_workspace", "reason": "报告记录的是 worktree，但该目录不存在。"}
        if not worktree_registered(repo, worktree):
            return {
                "result": "not_registered",
                "reason": "工作区存在，但不在该仓库的 git worktree 注册表中；归属不清。",
            }
    else:
        if worktree.exists():
            return {
                "result": "ambiguous",
                "reason": "报告记录的是 existing 模式，但同一交接目录下还有 worktree；请确认哪一个是你的接手目录。",
            }
        if not repo.exists():
            return {"result": "missing_workspace", "reason": "报告记录的是 existing 模式，但仓库目录不存在。"}
    instruction = next_info.get("instruction_file")
    handoff_md = next_info.get("handoff_md")
    evidence_md = next_info.get("evidence_md")
    if not (
        _same_path(instruction, materials / "instructions.md")
        and _same_path(handoff_md, materials / "handoff.md")
        and _same_path(evidence_md, materials / "evidence.md")
    ):
        return {"result": "old_report", "reason": "报告缺少实际材料路径，或路径与当前交接目录不一致。"}
    missing = [name for name in ("instructions.md", "handoff.md", "evidence.md") if not (materials / name).is_file()]
    if missing:
        return {"result": "materials_missing", "reason": "材料不完整：" + "、".join(missing)}
    if identity.get("result") != "verified":
        return {"result": "identity_failed", "reason": "当前 B 仓库身份与交接不一致。"}
    workspace = expected_workspace
    try:
        head = str(run_git(workspace, "rev-parse", "HEAD")).strip()
    except GitError as exc:
        return {"result": "bad_workspace", "reason": f"工作区不是可用的 Git 检出: {exc}"}
    baseline = handoff["git_scene"]["baseline_commit"]["sha"]
    try:
        ancestor = git_ok(workspace, "merge-base", "--is-ancestor", baseline, head)
    except Exception:
        ancestor = False
    if not ancestor:
        return {"result": "history_mismatch", "reason": "工作区 HEAD 不包含交接基线，不能确认为同一次接手。"}
    try:
        progress = workspace_progress(workspace, baseline)
    except GitError as exc:
        return {"result": "bad_workspace", "reason": f"无法读取工作区进度: {exc}"}
    return {
        "result": "verified",
        "report": report,
        "workspace": workspace,
        "decision": decision,
        "progress": progress,
        "report_path": str(report_path),
        "instruction_file": str(materials / "instructions.md"),
        "materials": str(materials),
    }


def receive_targets(workspace_root: Path, handoff: dict) -> dict:
    handoff_dir = workspace_root / safe_handoff_dir(handoff["handoff_id"])
    return {
        "handoff_dir": str(handoff_dir),
        "worktree": str(handoff_dir / "worktree"),
        "materials": str(handoff_dir / "materials"),
        "report_path": str(handoff_dir / "receive-report.json"),
    }


def build_receive_plan(bundle: dict, repo: Path, workspace_root: Path) -> dict:
    """Read-only receive plan shared by the CLI plan command and the host.

    Mirrors the decisions in cmd_apply without creating, deleting or resetting
    anything. apply remains authoritative and re-checks every boundary.
    """
    handoff = bundle["handoff"]
    targets = receive_targets(workspace_root, handoff)
    report_path = Path(targets["report_path"])
    plan = {
        "plan_version": "agenttransfer.receive-plan.v1",
        "generated_at": now_iso(),
        "bundle": _bundle_block(bundle),
        "handoff_id": handoff["handoff_id"],
        "project": handoff["source_and_scope"]["project"]["display_name"],
        "task": handoff["current_task"]["title"],
        "repo": {"path": str(repo), "is_git": False},
        "workspace_root": str(workspace_root),
        "target": targets,
        "decision": "error",
        "mode": None,
        "workspace": None,
        "repeat": False,
        "can_apply": False,
        "diffs": [],
        "warnings": [],
        "reason": "",
        "action_label": "无法继续",
        "b_original": {},
    }
    if not repo.exists() or not repo.is_dir():
        plan["decision"] = "not_git_repo"
        plan["reason"] = f"选择的目录不存在或不是目录: {repo}"
        plan["action_label"] = "重新选择仓库"
        return plan
    if not (repo / ".git").exists():
        plan["decision"] = "not_git_repo"
        plan["reason"] = "选择的目录不是 Git 工作区（没有 .git）。"
        plan["action_label"] = "重新选择仓库"
        return plan
    try:
        workspace_root.relative_to(repo)
        inside_repo = True
    except ValueError:
        inside_repo = False
    if workspace_root == repo or inside_repo:
        plan["decision"] = "workspace_root_inside_repo"
        plan["reason"] = "隔离工作区不能建在原仓库内部；请选择仓库外的目录。"
        plan["action_label"] = "更换工作区根目录"
        return plan
    if workspace_root.exists() and not workspace_root.is_dir():
        plan["decision"] = "bad_workspace_root"
        plan["reason"] = "工作区根路径已存在，但不是目录。"
        plan["action_label"] = "更换工作区根目录"
        return plan

    info = repo_info(repo)
    identity = check_identity(repo, handoff, info)
    before_status = status_sets(repo)
    plan["repo"] = {
        "path": str(repo),
        "is_git": True,
        "toplevel": str(info["toplevel"]),
        "head": info["head"],
        "head_short": info["head"][:12],
        "branch": info["branch"],
        "root_commits": info["root_commits"],
        "remote": info["remote"],
        "remote_normalized": info["remote_normalized"],
        "worktree_config": worktree_config_enabled(repo),
        "status": {
            "staged": before_status["staged"],
            "unstaged": before_status["unstaged"],
            "untracked": before_status["untracked"],
        },
    }
    plan["identity"] = identity
    plan["b_original"] = {
        "head_before": info["head"],
        "status_before": {
            "staged": before_status["staged"],
            "unstaged": before_status["unstaged"],
            "untracked": before_status["untracked"],
        },
    }
    if identity["result"] == "wrong_repository":
        plan["decision"] = "wrong_repository"
        plan["reason"] = "仓库根提交与交接不一致，不能确认是同一个项目。"
        plan["action_label"] = "重新选择仓库"
        return plan
    if identity["result"] == "baseline_missing":
        plan["decision"] = "baseline_missing"
        plan["reason"] = f"仓库相同，但缺少源基线提交 {identity['source_baseline']}。"
        plan["action_label"] = "先获取基线提交"
        return plan
    if identity["remote_match"] is False:
        plan["warnings"].append("根提交匹配，但 origin URL 归一化后不同；按辅助信息处理，不单独判定身份。")

    if Path(targets["handoff_dir"]).exists():
        check = verify_existing_workspace(
            bundle, handoff, repo, Path(targets["worktree"]), Path(targets["materials"]), report_path, identity
        )
        if check["result"] == "verified":
            progress = check["progress"]
            plan["decision"] = "existing_progress"
            plan["mode"] = check["decision"]
            plan["workspace"] = str(check["workspace"])
            plan["repeat"] = True
            plan["can_apply"] = True
            plan["action_label"] = "继续上次接手"
            plan["reason"] = "目标工作区已存在，报告、包摘要、仓库身份与 worktree 注册均可核实；将继续使用已有工作区。"
            plan["progress"] = progress
            plan["existing_report"] = check["report"]
            plan["existing_report_path"] = str(report_path)
            plan["instruction_file"] = check["instruction_file"]
            plan["materials"] = check["materials"]
            plan["next"] = {
                "open_directory": str(check["workspace"]),
                "instruction_file": check["instruction_file"],
                "handoff_md": str(Path(targets["materials"]) / "handoff.md"),
                "evidence_md": str(Path(targets["materials"]) / "evidence.md"),
            }
        else:
            plan["decision"] = "blocked_existing"
            plan["repeat"] = True
            plan["reason"] = check.get("reason", check["result"])
            plan["blocked_code"] = check["result"]
            plan["action_label"] = "归属不清，停止"
            recorded = ""
            try:
                raw = json.loads(report_path.read_text(encoding="utf-8"))
                recorded = str((raw.get("scene") or {}).get("workspace") or "")
                plan["existing_report"] = raw
            except (OSError, json.JSONDecodeError):
                pass
            if recorded:
                plan["recorded_workspace"] = recorded
            plan["instruction_file"] = str(Path(targets["materials"]) / "instructions.md")
            plan["warnings"].append("不会删除、覆盖或重置这个已存在的目录；请人工确认归属，或换一个全新的工作区根目录。")
        return plan

    diffs = compare_scene_exact(repo, handoff, bundle)
    if diffs:
        plan["decision"] = "worktree"
        plan["mode"] = "worktree"
        plan["workspace"] = targets["worktree"]
        plan["can_apply"] = True
        plan["action_label"] = "确认后在隔离工作区恢复"
        plan["reason"] = "现场与交接不一致；将在仓库外创建 git worktree 并三层恢复，B 原目录保持不变。"
        plan["diffs"] = diffs
    else:
        plan["decision"] = "existing"
        plan["mode"] = "existing"
        plan["workspace"] = str(repo)
        plan["can_apply"] = True
        plan["action_label"] = "直接使用原目录"
        plan["reason"] = "现场与交接完全一致，且 B 没有额外未提交改动。"
    plan["next"] = {
        "open_directory": plan["workspace"],
        "instruction_file": str(Path(targets["materials"]) / "instructions.md"),
        "handoff_md": str(Path(targets["materials"]) / "handoff.md"),
        "evidence_md": str(Path(targets["materials"]) / "evidence.md"),
    }
    return plan


def cmd_plan(args: argparse.Namespace) -> int:
    bundle = read_bundle(Path(args.bundle))
    repo = Path(args.repo).resolve()
    workspace_root = Path(args.workspace_root).resolve() if args.workspace_root else (
        repo.parent / "agenttransfer-workspaces"
    ).resolve()
    plan = build_receive_plan(bundle, repo, workspace_root)
    if args.json:
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return 0
    handoff = bundle["handoff"]
    print("RECEIVE PLAN（只读）")
    print("bundle      ", plan["bundle"]["path"], plan["bundle"]["sha256"][:16] + "…")
    print("repo        ", plan["repo"]["path"])
    print("baseline    ", handoff["git_scene"]["baseline_commit"]["short_sha"])
    print("workspace   ", plan["workspace"] or "(待定)")
    print("decision    ", plan["decision"], "→", plan["action_label"])
    print("can apply   ", plan["can_apply"])
    print("reason      ", plan["reason"])
    for diff in plan["diffs"][:8]:
        print("diff        ", diff)
    for warning in plan["warnings"]:
        print("warning     ", warning)
    if plan["decision"] == "existing_progress":
        progress = plan.get("progress") or {}
        print(
            "progress    ",
            f"commits ahead: {progress.get('commits_ahead', 0)}; "
            f"staged: {len(progress.get('staged', []))}, "
            f"unstaged: {len(progress.get('unstaged', []))}, "
            f"untracked: {len(progress.get('untracked', []))}",
        )
    return 0


def acquire_apply_lock(workspace_root: Path, handoff_id: str) -> tuple[bool, Path]:
    lock = workspace_root / f".{safe_handoff_dir(handoff_id)}.apply.lock"
    try:
        fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return False, lock
    except OSError:
        return False, lock
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps({"pid": os.getpid(), "created_at": now_iso(), "handoff_id": handoff_id}) + "\n")
    return True, lock


def release_apply_lock(lock: Path, created: bool) -> None:
    if not created:
        return
    try:
        lock.unlink()
    except OSError:
        pass


def safe_handoff_dir(handoff_id: str) -> str:
    value = re.sub(r"[^A-Za-z0-9._-]+", "-", handoff_id).strip(".-")
    return (value or "handoff")[:80]


def write_receive_report(report_path: Path, report: dict) -> None:
    data = dump_json(report)
    write_atomic(report_path, data)
    stamp = re.sub(r"[^0-9A-Za-z]+", "", report["generated_at"])
    history = report_path.parent / "reports"
    write_atomic(history / f"receive-{stamp}-{report['result']}.json", data)


def extract_materials(
    bundle: dict, workspace: Path, materials: Path, mode: str, replace: bool = True
) -> list[str]:
    handoff = bundle.get("handoff")
    if not isinstance(handoff, dict):
        raise ApplyError("交接包缺少 handoff 数据")
    files = bundle.get("files") or {}
    material_names = (
        "handoff.json",
        "schema/handoff.v0.schema.json",
        "schema/bundle.v0.schema.json",
    )
    missing = [name for name in material_names if not isinstance(files.get(name), bytes)]
    if missing:
        raise ApplyError("交接包缺少可读材料: " + "、".join(missing))
    staged_patch = bundle.get("staged_patch")
    unstaged_patch = bundle.get("unstaged_patch")
    if not isinstance(staged_patch, bytes) or not isinstance(unstaged_patch, bytes):
        raise ApplyError("交接包缺少补丁材料: patches/staged.patch、patches/unstaged.patch")
    tmp = materials.with_name(materials.name + f".tmp-{os.getpid()}")
    rmtree(tmp)
    tmp.mkdir(parents=True, exist_ok=True)
    try:
        (tmp / "handoff.json").write_bytes(files["handoff.json"])
        (tmp / "handoff.md").write_text(render_handoff_md(handoff), encoding="utf-8", newline="\n")
        (tmp / "evidence.md").write_text(render_evidence_md(handoff), encoding="utf-8", newline="\n")
        (tmp / "instructions.md").write_text(
            render_instructions_md(handoff, workspace, materials, mode),
            encoding="utf-8",
            newline="\n",
        )
        (tmp / "schema").mkdir(exist_ok=True)
        (tmp / "schema" / "handoff.v0.schema.json").write_bytes(
            files["schema/handoff.v0.schema.json"]
        )
        (tmp / "schema" / "bundle.v0.schema.json").write_bytes(
            files["schema/bundle.v0.schema.json"]
        )
        (tmp / "patches").mkdir(exist_ok=True)
        (tmp / "patches" / "staged.patch").write_bytes(staged_patch)
        (tmp / "patches" / "unstaged.patch").write_bytes(unstaged_patch)
        (tmp / "README.txt").write_text(
            "AgentTransfer 可读材料（只读）\n"
            "1. handoff.md：接手卡\n"
            "2. evidence.md：规则原文与证据位置\n"
            "3. instructions.md：可复制到新 TRAE 会话的接手指令\n"
            "4. handoff.json 与 schema/：原始数据与契约\n"
            "5. patches/：暂存与未暂存补丁，仅供核对，不要再次应用\n",
            encoding="utf-8",
            newline="\n",
        )
        if materials.exists():
            if not replace:
                raise ApplyError(f"材料目录已存在，按保护策略不覆盖: {materials}")
            rmtree(materials)
        os.replace(tmp, materials)
    finally:
        if tmp.exists():
            rmtree(tmp)
    files = sorted(str(path.relative_to(materials)) for path in materials.rglob("*") if path.is_file())
    if "handoff.md" not in files or "evidence.md" not in files or "instructions.md" not in files:
        raise ApplyError("可读材料解包后缺少必要文件")
    return files


def _guard_runner_config() -> dict:
    if getattr(sys, "frozen", False):
        return {"mode": "frozen", "exe": str(Path(sys.executable).resolve())}
    return {
        "mode": "source",
        "python": str(Path(sys.executable).resolve()),
        "guard_py": str(Path(__file__).resolve().with_name("guard.py")),
    }


def _write_if_missing(path: Path, data: bytes, written: list[str]) -> bool:
    if path.exists():
        return False
    ensure_parent(path)
    write_atomic(path, data)
    written.append(str(path))
    return True


def _write_guard_material(path: Path, data: bytes, written: list[str]) -> None:
    """Guard material is a derived artifact: replace it, then make it read-only."""
    if path.exists():
        try:
            os.chmod(path, 0o644)
        except OSError:
            pass
    ensure_parent(path)
    write_atomic(path, data)
    written.append(str(path))
    try:
        os.chmod(path, 0o444)
    except OSError:
        pass


AGENTS_MD_NAME = "AGENTS.md"
AGENTS_MD_BEGIN = "<!-- agenttransfer:begin -->"
AGENTS_MD_END = "<!-- agenttransfer:end -->"
AGENTS_MD_SIDECAR = Path(".agenttransfer") / "agents-md.json"
AGENTS_MD_VERSION = "agenttransfer.agents-md.v1"

_TASK_STATUS_LABELS = {
    "not_started": "未开始",
    "in_progress": "进行中",
    "blocked": "受阻",
    "done": "已完成",
    "unknown": "未知",
}


class AgentsMdError(RuntimeError):
    """The existing AGENTS.md cannot be merged without guessing."""


def render_agents_md(
    handoff: dict,
    guard: dict | None = None,
    materials: Path | None = None,
) -> str:
    """Render the marker-wrapped AGENTS.md projection.

    The projection only says where to read what. It must stay deterministic:
    repeated attach compares bytes and replaces the marked segment instead of
    appending a second copy.
    """
    project = handoff["source_and_scope"]["project"]
    task = handoff["current_task"]
    baseline = handoff["git_scene"]["baseline_commit"]["sha"]
    status = task.get("status", "unknown")
    status_label = _TASK_STATUS_LABELS.get(status, status)
    materials_prefix = "../materials" if materials is not None else "materials"

    protected = []
    for path in task.get("protected_paths") or []:
        protected.append((path, "protected_paths"))
    frozen, _ = partition_frozen_tests(task.get("frozen_tests"))
    for path in frozen:
        if path not in {row[0] for row in protected}:
            protected.append((path, "frozen_tests"))

    lines = [
        AGENTS_MD_BEGIN,
        f"# AgentTransfer 接手入口：{project['display_name']}",
        "",
        "> 本段由 AgentTransfer 自动生成，只负责指路；重新 attach 会整体替换本段，"
        "请不要在本段内写笔记。",
        "",
        f"- 当前任务：{task['title']}",
        f"- 任务状态：`{status}`（{status_label}）",
        f"- handoff：`{handoff['handoff_id']}`",
        f"- 基线提交：`{baseline}`",
        "",
        "## 先读什么",
        "",
        f"- `{materials_prefix}/handoff.md`：接手卡（任务、已完成、待办与验证命令）",
        f"- `{materials_prefix}/evidence.md`：规则原文与证据位置",
        f"- `{materials_prefix}/rules/agenttransfer.md`：可执行规则摘要",
    ]
    if guard is not None:
        lines.append(
            f"- `{materials_prefix}/guard/guard.json`：守卫检查项（{len(guard['checks'])} 项）"
        )
    if materials is not None:
        lines.append(f"- 材料目录（本机）：`{materials}`")
    lines += [
        "",
        "## 允许改动",
        "",
        *[f"- `{path}`" for path in task["allowed_paths"]],
        "",
        "## 受保护 / 冻结文件（不得修改）",
        "",
    ]
    if protected:
        lines += [f"- `{path}`（来源：`{source}`）" for path, source in protected]
    else:
        lines.append("- （无）")
    lines += [
        "",
        "## 验证命令（改完逐条运行并对照期望）",
        "",
    ]
    for command in task["verification"]["commands"]:
        lines += [
            f"- `{command['command_id']}`（cwd：`{command['cwd']}`）",
            f"  - 命令：`{command['command']}`",
            f"  - 期望：{command['expected']}",
        ]
    lines += [
        "",
        "## 硬约束",
        "",
        "- 不得 `git reset`、不得改写历史，也不要丢弃他人的未提交改动。",
        "- 不得修改受保护或冻结文件。",
        "- 只改允许路径内的文件；超范围改动会被 pre-commit 守卫拦下。",
        AGENTS_MD_END,
    ]
    return "\n".join(lines) + "\n"


def merge_agents_md(existing: str, segment: str) -> str:
    """Append the marked segment, or replace an existing one in place."""
    begin_count = existing.count(AGENTS_MD_BEGIN)
    end_count = existing.count(AGENTS_MD_END)
    if begin_count == 0 and end_count == 0:
        if not existing:
            return segment
        if existing.endswith("\n\n") or existing.endswith("\r\n\r\n"):
            return existing + segment
        if existing.endswith("\n"):
            return existing + "\n" + segment
        return existing + "\n\n" + segment
    if begin_count != 1 or end_count != 1:
        raise AgentsMdError(
            "已有 AGENTS.md 的 agenttransfer 标记段不完整或重复，拒绝猜测；"
            f"begin={begin_count}，end={end_count}"
        )
    start = existing.index(AGENTS_MD_BEGIN)
    stop = existing.index(AGENTS_MD_END)
    if stop < start:
        raise AgentsMdError("已有 AGENTS.md 的结束标记出现在开始标记之前，拒绝改写")
    tail = existing[stop + len(AGENTS_MD_END):]
    if tail.startswith("\r\n"):
        tail = tail[2:]
    elif tail.startswith("\n"):
        tail = tail[1:]
    return existing[:start] + segment + tail


def install_agents_md(
    workspace: Path,
    handoff: dict,
    guard: dict | None = None,
    materials: Path | None = None,
) -> dict:
    """Write AGENTS.md and its sidecar without touching user-written content.

    Never raises: the projection is auxiliary, so a failure is recorded and
    apply continues with the existing materials.
    """
    workspace = Path(workspace)
    path = workspace / AGENTS_MD_NAME
    sidecar = workspace / AGENTS_MD_SIDECAR
    block = {
        "path": str(path),
        "sidecar": str(sidecar),
        "written": False,
        "changed": False,
        "sidecar_changed": False,
        "segment_sha256": None,
        "segment_bytes": 0,
    }
    try:
        segment = render_agents_md(handoff, guard, materials)
        segment_bytes = segment.encode("utf-8")
        block["segment_sha256"] = sha256_bytes(segment_bytes)
        block["segment_bytes"] = len(segment_bytes)

        existing = ""
        if path.is_file():
            with open(path, "r", encoding="utf-8", newline="") as handle:
                existing = handle.read()
        merged = merge_agents_md(existing, segment)
        if not path.is_file() or merged != existing:
            ensure_parent(path)
            write_atomic(path, merged.encode("utf-8"))
            block["changed"] = True

        previous_sha = None
        if sidecar.is_file():
            try:
                previous_sha = json.loads(sidecar.read_text(encoding="utf-8")).get(
                    "segment_sha256"
                )
            except (OSError, json.JSONDecodeError, AttributeError):
                previous_sha = None
        if previous_sha != block["segment_sha256"]:
            write_atomic(
                sidecar,
                dump_json(
                    {
                        "agents_md_version": AGENTS_MD_VERSION,
                        "handoff_id": handoff["handoff_id"],
                        "path": AGENTS_MD_NAME,
                        "segment_sha256": block["segment_sha256"],
                        "segment_bytes": block["segment_bytes"],
                        "written_at": now_iso(),
                    }
                ),
            )
            block["sidecar_changed"] = True
        block["written"] = True
        return block
    except Exception as exc:  # noqa: BLE001 - 投影失败不得拖垮 apply
        block["error"] = str(exc)
        return block


def _guard_hook_ps1_text() -> str:
    return r'''param([string]$Repo = (Get-Location).Path)
$ErrorActionPreference = "Stop"
$GuardDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$GuardJson = Join-Path $GuardDir "guard.json"
$Report = Join-Path $GuardDir "hook-report.json"
$RunnerPath = Join-Path $GuardDir "runner.json"
if (-not (Test-Path $RunnerPath)) {
  Write-Error "缺少 runner.json"
  exit 2
}
$Runner = Get-Content -Raw -Encoding UTF8 $RunnerPath | ConvertFrom-Json
function Quote-Arg([string]$Value) {
  return '"' + $Value.Replace('"', '\"') + '"'
}
$RepoArg = Quote-Arg $Repo
$GuardArg = Quote-Arg $GuardJson
$ReportArg = Quote-Arg $Report
try {
  if ($Runner.mode -eq "frozen") {
    $exe = $Runner.exe
    $arguments = @("--guard", "run", "--repo", $RepoArg, "--guard", $GuardArg, "--report", $ReportArg, "--mode", "staged", "--static-only")
  } else {
    $exe = $Runner.python
    $arguments = @((Quote-Arg $Runner.guard_py), "run", "--repo", $RepoArg, "--guard", $GuardArg, "--report", $ReportArg, "--mode", "staged", "--static-only")
  }
  $process = Start-Process -FilePath $exe -ArgumentList $arguments -Wait -PassThru -NoNewWindow
  exit $process.ExitCode
} catch {
  Write-Error $_
  exit 2
}
'''


def _guard_pre_commit_text() -> str:
    return """#!/bin/sh
HOOK_DIR=$(cd "$(dirname "$0")" && pwd)
REPO_ROOT=$(git rev-parse --show-toplevel 2>/dev/null) || REPO_ROOT=$(pwd)
exec powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$HOOK_DIR/../guard-hook.ps1" -Repo "$REPO_ROOT"
"""


def _guard_cmd_text() -> str:
    return """@echo off
setlocal
if "%~1"=="" (
  echo usage: guard.cmd ^<workspace^>
  exit /b 2
)
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0guard-hook.ps1" -Repo "%~1"
exit /b %ERRORLEVEL%
"""


def _rule_status_marker(rule: dict) -> str:
    status = rule["status"]
    if status == "superseded":
        label = "superseded（已被取代，不得重新启用）"
        if rule.get("superseded_by_rule_id"):
            label += f"，由 {rule['superseded_by_rule_id']} 取代"
        return label
    if status == "abandoned":
        return "abandoned（已放弃，不得重新启用）"
    if status == "unresolved":
        return "unresolved（未决，不得自行推断）"
    return status


def render_guard_rules_md(handoff: dict, guard: dict | None = None) -> str:
    project = handoff["source_and_scope"]["project"]
    task = handoff["current_task"]
    baseline = handoff["git_scene"]["baseline_commit"]["sha"]
    protected = []
    for path in task.get("protected_paths") or []:
        protected.append((path, "current_task.protected_paths"))
    frozen, _ = partition_frozen_tests(task.get("frozen_tests"))
    for path in frozen:
        if path not in {row[0] for row in protected}:
            protected.append((path, "current_task.frozen_tests"))

    lines = [
        "# AgentTransfer 接手规则",
        "",
        f"- 项目：{project['display_name']}",
        f"- 任务：{task['title']}",
        f"- handoff：`{handoff['handoff_id']}`",
        f"- 基线提交：`{baseline}`",
        "",
        "## 允许改动",
        "",
        *[f"- `{path}`" for path in task["allowed_paths"]],
        "",
        "## 受保护文件",
        "",
        *[f"- `{path}`（来源：`{source}`）" for path, source in protected],
        "",
        "## 规则",
        "",
    ]
    for rule in handoff["rules"]:
        lines.append(
            f"- `{rule['rule_id']}` **{_rule_status_marker(rule)}** · "
            f"{rule['topic']}：{rule['statement']}"
        )
    lines += ["", "## 断言", ""]
    assertions = task["verification"].get("assertions") or []
    if assertions:
        for assertion in assertions:
            lines.append(
                f"- `{assertion['assertion_id']}` {assertion['kind']} → "
                f"`{assertion['target']}`：{assertion['message']}"
            )
    else:
        lines.append("- 本 handoff 没有断言；守卫只编译 scope、protected 与 command 检查。")
    lines += ["", "## 验证命令", ""]
    for command in task["verification"]["commands"]:
        lines.append(
            f"- `{command['command_id']}` `{command['command']}`"
            f"（cwd `{command['cwd']}`，期望：{command['expected']}）"
        )
    lines += [
        "",
        "## 守卫使用",
        "",
        "- `guard.json` 与 `GUARD.md` 由 handoff 编译生成；不要手改。",
        "- 提交时钩子只做静态检查，不执行命令。",
        "- 命令检查由用户显式运行；未运行的命令不会被写成 pass。",
        "- 钩子未安装时，运行 `materials/guard/guard.cmd <workspace>`。",
        "",
    ]
    return "\n".join(lines)


def render_guard_system_prompt_md(handoff: dict, guard: dict | None = None) -> str:
    task = handoff["current_task"]
    frozen, _ = partition_frozen_tests(task.get("frozen_tests"))
    protected = list(task.get("protected_paths") or []) + frozen
    lines = [
        "# AgentTransfer 接手 Agent 系统提示",
        "",
        "你正在接手一个由 AgentTransfer 恢复的隔离工作区。",
        "",
        f"- 当前任务：{task['title']}",
        f"- 允许改动：{', '.join(task['allowed_paths']) or '（无）'}",
        f"- 受保护文件：{', '.join(protected) or '（无）'}",
        "",
        "## 硬约束",
        "",
        "1. 只修改允许改动路径；不得修改受保护文件或冻结测试。",
        "2. 不得 reset、覆盖或改写已有提交；优先继续上次进度。",
        "3. superseded/abandoned 规则不得重新启用；unresolved 不得自行推断。",
        "4. 提交前钩子只做静态检查；测试命令必须由用户显式运行，钩子不会自动执行。",
        "5. 守卫失败时不得提交；先修复失败项再继续。",
        "",
        "## 参考文件",
        "",
        "- `materials/guard/guard.json`",
        "- `materials/guard/GUARD.md`",
        "- `materials/rules/agenttransfer.md`",
        "",
    ]
    return "\n".join(lines)


def worktree_config_enabled(repo: Path) -> bool:
    """Return True when the repository allows per-worktree config."""
    return str(
        run_git(repo, "config", "--get", "extensions.worktreeConfig", check=False)
    ).strip().lower() == "true"


def _install_worktree_hook(
    worktree: Path,
    hooks_dir: Path,
    pre_commit: Path,
    guard_cmd: Path,
    enable_worktree_config: bool = False,
) -> dict:
    block = {
        "installed": False,
        "path": None,
        "reason": "",
        "guard_cmd": str(guard_cmd),
    }
    if not worktree.is_dir():
        block["reason"] = "隔离工作区不存在；未安装钩子。"
        return block
    enabled = worktree_config_enabled(worktree)
    if not enabled and enable_worktree_config:
        try:
            run_git(worktree, "config", "extensions.worktreeConfig", "true")
        except GitError as exc:
            block["extensions_worktree_config"] = False
            block["reason"] = (
                f"开启 extensions.worktreeConfig 失败：{exc}；未安装钩子。"
            )
            return block
        enabled = worktree_config_enabled(worktree)
        block["enabled_by_apply"] = enabled
    block["extensions_worktree_config"] = enabled
    if not enabled:
        block["blocked_reason"] = "worktree_config_disabled"
        block["enable_command"] = (
            f'git -C "{worktree}" config extensions.worktreeConfig true'
        )
        block["reason"] = (
            "extensions.worktreeConfig 未启用；钩子未安装，当前只有手动守卫。"
            "可加 --enable-worktree-config 重新执行 apply 自动开启并安装，"
            "或先运行 enable_command 再重跑 apply。"
        )
        return block

    def same_path(value: str) -> bool:
        if not value:
            return False
        candidate = Path(value)
        if not candidate.is_absolute():
            candidate = worktree / candidate
        try:
            return candidate.resolve() == hooks_dir.resolve()
        except OSError:
            return False

    current = str(
        run_git(worktree, "config", "--worktree", "--get", "core.hooksPath", check=False)
    ).strip()
    block["core_hooks_path_before"] = current or None
    if current and same_path(current):
        block["installed"] = True
        block["path"] = str(pre_commit)
        block["reason"] = "worktree core.hooksPath 已指向守卫钩子。"
        return block
    if current:
        block["reason"] = "worktree 已配置其他 core.hooksPath，未覆盖；钩子未安装。"
        return block
    try:
        run_git(
            worktree,
            "config",
            "--worktree",
            "core.hooksPath",
            str(hooks_dir.resolve()).replace("\\", "/"),
        )
    except GitError as exc:
        block["reason"] = f"设置 worktree core.hooksPath 失败：{exc}；钩子未安装。"
        return block
    configured = str(
        run_git(worktree, "config", "--worktree", "--get", "core.hooksPath", check=False)
    ).strip()
    block["core_hooks_path_after"] = configured or None
    if same_path(configured):
        block["installed"] = True
        block["path"] = str(pre_commit)
        block["reason"] = (
            "已通过 worktree config 设置 core.hooksPath；钩子只做静态检查。"
        )
    else:
        block["reason"] = "设置后回读 core.hooksPath 不一致；钩子未安装。"
    return block


def install_guard(
    bundle: dict,
    handoff: dict,
    workspace: Path,
    materials: Path,
    mode: str,
    worktree: Path | None,
    enable_worktree_config: bool = False,
) -> dict:
    guard_dir = materials / "guard"
    hooks_dir = guard_dir / "hooks"
    rules_dir = materials / "rules"
    guard_json = guard_dir / "guard.json"
    guard_md = guard_dir / "GUARD.md"
    guard_cmd = guard_dir / "guard.cmd"
    pre_commit = hooks_dir / "pre-commit"
    rules_md = rules_dir / "agenttransfer.md"
    system_prompt = rules_dir / "system-prompt.md"
    runner_json = guard_dir / "runner.json"

    block = {
        "compiled": False,
        "guard_path": "",
        "rules_path": "",
        "system_prompt_path": "",
        "hook": {
            "installed": False,
            "path": None,
            "reason": "",
            "guard_cmd": str(guard_cmd),
        },
        "initial": {
            "result": "not_run",
            "failed_check_ids": [],
        },
        "skipped_frozen_tests": [],
        "agents_md": {
            "path": str(workspace / AGENTS_MD_NAME),
            "written": False,
            "reason": "",
        },
    }
    written: list[str] = []
    try:
        guard_dir.mkdir(parents=True, exist_ok=True)
        hooks_dir.mkdir(parents=True, exist_ok=True)
        rules_dir.mkdir(parents=True, exist_ok=True)

        tools_dir = str(Path(__file__).resolve().parent)
        if tools_dir not in sys.path:
            sys.path.insert(0, tools_dir)
        import guard as guard_tool

        handoff_bytes = bundle["files"]["handoff.json"]
        handoff_sha = sha256_bytes(handoff_bytes)
        handoff_material = materials / "handoff.json"
        try:
            existing_handoff = (
                handoff_material.read_bytes() if handoff_material.is_file() else None
            )
        except OSError:
            existing_handoff = None
        if existing_handoff != handoff_bytes:
            ensure_parent(handoff_material)
            write_atomic(handoff_material, handoff_bytes)
            written.append(str(handoff_material))

        guard_doc = None
        error = ""
        diagnostics: dict = {}
        try:
            guard_doc = guard_tool.compile_guard(handoff, handoff_sha, diagnostics=diagnostics)
            block["skipped_frozen_tests"] = diagnostics.get("skipped_frozen_tests", [])
        except Exception as exc:  # noqa: BLE001
            error = f"guard 编译失败：{exc}"

        if mode == "worktree":
            block["agents_md"] = install_agents_md(
                workspace, handoff, guard_doc, materials
            )
        else:
            block["agents_md"] = {
                "path": str(workspace / AGENTS_MD_NAME),
                "written": False,
                "reason": (
                    "existing 模式直接使用 B 的仓库，按约定不向原目录添加文件；"
                    "请按 materials/instructions.md 接手。"
                ),
            }

        guard_rewritten = False
        if guard_doc is not None:
            existing_sha = ""
            if guard_json.is_file():
                try:
                    existing_sha = guard_tool._load_guard_doc(guard_json)["handoff_sha256"]
                except Exception:  # noqa: BLE001 - 坏的派生物直接覆盖
                    existing_sha = ""
            if not guard_json.is_file() or existing_sha != guard_doc["handoff_sha256"]:
                _write_guard_material(
                    guard_json, guard_tool.dump_json_bytes(guard_doc), written
                )
                write_atomic(
                    guard_md,
                    guard_tool.render_guard_md(guard_doc, handoff).encode("utf-8"),
                )
                written.append(str(guard_md))
                guard_rewritten = True
        if guard_doc is None:
            _write_if_missing(
                rules_md,
                render_guard_rules_md(handoff, None).encode("utf-8"),
                written,
            )
            _write_if_missing(
                system_prompt,
                render_guard_system_prompt_md(handoff, None).encode("utf-8"),
                written,
            )
            block["rules_path"] = str(rules_md)
            block["system_prompt_path"] = str(system_prompt)
            block["error"] = error or "guard 未编译"
            block["hook"]["reason"] = (
                "guard 未编译，未安装钩子；未声称已保护。"
            )
            block["initial"] = {
                "result": "not_run",
                "failed_check_ids": [],
                "reason": error or "guard 未编译",
            }
            return block

        if not guard_rewritten:
            _write_if_missing(
                guard_md,
                guard_tool.render_guard_md(guard_doc, handoff).encode("utf-8"),
                written,
            )
        _write_if_missing(pre_commit, _guard_pre_commit_text().encode("utf-8"), written)
        _write_if_missing(guard_dir / "guard-hook.ps1", _guard_hook_ps1_text().encode("utf-8"), written)
        _write_if_missing(guard_cmd, _guard_cmd_text().encode("utf-8"), written)
        _write_if_missing(
            runner_json,
            (json.dumps(_guard_runner_config(), ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
            written,
        )
        _write_if_missing(
            rules_md,
            render_guard_rules_md(handoff, guard_doc).encode("utf-8"),
            written,
        )
        _write_if_missing(
            system_prompt,
            render_guard_system_prompt_md(handoff, guard_doc).encode("utf-8"),
            written,
        )
        try:
            os.chmod(pre_commit, 0o755)
        except OSError:
            pass

        block.update(
            compiled=True,
            guard_path=str(guard_json),
            rules_path=str(rules_md),
            system_prompt_path=str(system_prompt),
            files_written=written,
            guard_material_writable=os.access(guard_json, os.W_OK),
        )

        initial_report = guard_dir / "initial-report.json"
        args = argparse.Namespace(
            repo=str(workspace),
            guard=str(guard_json),
            report=str(initial_report),
            mode="workspace",
            static_only=True,
            timeout=120,
        )
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                code = guard_tool.cmd_run(args)
            if initial_report.is_file():
                report = json.loads(initial_report.read_text(encoding="utf-8"))
                block["initial"] = {
                    "result": report.get("result", "error"),
                    "failed_check_ids": [
                        check["check_id"]
                        for check in report.get("checks", [])
                        if check.get("result") == "fail"
                    ],
                    "mode": "static",
                    "report_path": str(initial_report),
                    "exit_code": code,
                    "command_checks_skipped": report.get("command_checks_skipped", 0),
                }
            else:
                block["initial"] = {
                    "result": "error",
                    "failed_check_ids": [],
                    "mode": "static",
                    "report_path": str(initial_report),
                    "exit_code": code,
                    "error": "initial 报告未生成",
                }
        except Exception as exc:  # noqa: BLE001
            block["initial"] = {
                "result": "error",
                "failed_check_ids": [],
                "mode": "static",
                "error": str(exc),
            }

        if mode == "worktree" and worktree is not None:
            block["hook"] = _install_worktree_hook(
                worktree,
                hooks_dir,
                pre_commit,
                guard_cmd,
                enable_worktree_config,
            )
        else:
            block["hook"] = {
                "installed": False,
                "path": None,
                "reason": (
                    "existing 模式直接使用 B 的仓库，不安装钩子；"
                    "请运行 guard.cmd。"
                ),
                "guard_cmd": str(guard_cmd),
            }
        return block
    except Exception as exc:  # noqa: BLE001 - apply must not fail on guard setup
        block["compiled"] = False
        block["error"] = str(exc)
        block["hook"] = {
            "installed": False,
            "path": None,
            "reason": "守卫安装失败，未安装钩子；未声称已保护。",
            "guard_cmd": str(guard_cmd),
        }
        block["initial"] = {
            "result": "not_run",
            "failed_check_ids": [],
            "reason": str(exc),
        }
        return block


def apply_worktree_layers(
    repo: Path,
    worktree: Path,
    bundle: dict,
    handoff: dict,
    apply_dir: Path,
) -> list[dict]:
    scene = handoff["git_scene"]
    steps = []
    apply_dir.mkdir(parents=True, exist_ok=True)
    staged_file = apply_dir / "staged.patch"
    unstaged_file = apply_dir / "unstaged.patch"
    staged_file.write_bytes(bundle["staged_patch"])
    unstaged_file.write_bytes(bundle["unstaged_patch"])

    if bundle["staged_patch"]:
        try:
            run_git(worktree, "apply", "--index", "--binary", "--whitespace=nowarn", str(staged_file))
            staged_now, _ = patch_metadata(worktree, cached=True)
        except GitError as exc:
            raise ApplyError(f"暂存层应用失败: {exc}") from exc
    else:
        staged_now, _ = patch_metadata(worktree, cached=True)
    if staged_now != bundle["staged_patch"]:
        raise ApplyError("暂存层应用后回读不一致")
    steps.append(
        {
            "layer": "staged",
            "command": (
                "git apply --index --binary <staged.patch>"
                if bundle["staged_patch"]
                else "skipped (empty)"
            ),
            "result": "pass",
            "patch_sha256": sha256_bytes(bundle["staged_patch"]),
            "verified_sha256": sha256_bytes(staged_now),
            "files": [row["path"] for row in scene["staged"]["files"]],
        }
    )

    if bundle["unstaged_patch"]:
        try:
            run_git(worktree, "apply", "--binary", "--whitespace=nowarn", str(unstaged_file))
            unstaged_now, _ = patch_metadata(worktree, cached=False)
        except GitError as exc:
            raise ApplyError(f"未暂存层应用失败: {exc}") from exc
    else:
        unstaged_now, _ = patch_metadata(worktree, cached=False)
    if unstaged_now != bundle["unstaged_patch"]:
        raise ApplyError("未暂存层应用后回读不一致")
    steps.append(
        {
            "layer": "unstaged",
            "command": (
                "git apply --binary <unstaged.patch>"
                if bundle["unstaged_patch"]
                else "skipped (empty)"
            ),
            "result": "pass",
            "patch_sha256": sha256_bytes(bundle["unstaged_patch"]),
            "verified_sha256": sha256_bytes(unstaged_now),
            "files": [row["path"] for row in scene["unstaged"]["files"]],
        }
    )

    written = []
    try:
        for item in bundle["selected_files"]:
            rel = item["path"]
            target = worktree / rel
            tracked = bool(run_git(worktree, "ls-files", "--error-unmatch", rel, check=False))
            if tracked:
                raise ApplyError(f"选中新文件与已跟踪文件冲突: {rel}")
            if target.exists():
                raise ApplyError(f"选中新文件路径已被占用: {rel}")
            ensure_parent(target)
            write_atomic(target, item["data"])
            if target.read_bytes() != item["data"]:
                raise ApplyError(f"选中新文件写入后回读不一致: {rel}")
            written.append(rel)
        steps.append(
            {
                "layer": "untracked",
                "command": "write selected files as raw bytes",
                "result": "pass",
                "files": written,
                "sha256": {
                    item["path"]: sha256_bytes(item["data"]) for item in bundle["selected_files"]
                },
            }
        )
    except Exception as exc:
        raise ApplyError(f"选中新文件写入失败: {exc}") from exc

    return steps


def _bundle_block(bundle: dict) -> dict:
    return {
        "path": str(bundle["path"]),
        "sha256": bundle["sha256"],
        "bytes": bundle["bytes"],
        "snapshot_fingerprint": bundle["manifest"]["snapshot_fingerprint"],
        "manifest_digest": bundle["manifest"]["digest"],
    }


def _next_block(workspace: Path, materials: Path, handoff: dict) -> dict:
    return {
        "open_directory": str(workspace),
        "instruction_file": str(materials / "instructions.md"),
        "handoff_md": str(materials / "handoff.md"),
        "evidence_md": str(materials / "evidence.md"),
        "verification": [c["command"] for c in handoff["current_task"]["verification"]["commands"]],
    }


def _frozen_hashes(workspace: Path, handoff: dict) -> tuple[dict, list[dict]]:
    """Hash frozen tests; invalid or unreadable entries are recorded, never raised."""
    hashes = {}
    skipped = []
    for rel in handoff["current_task"].get("frozen_tests", []):
        if not safe_rel_path(rel):
            skipped.append({"path": str(rel)[:200], "reason": "skipped_invalid"})
            continue
        path = workspace / rel
        if not path.is_file():
            skipped.append({"path": rel, "reason": "unreadable"})
            continue
        try:
            hashes[rel] = sha256_file(path)
        except OSError:
            skipped.append({"path": rel, "reason": "unreadable"})
    return hashes, skipped


def _print_continue_paths(workspace: Path, materials: Path, report_path: Path, extra: str = "") -> None:
    print("workspace   ", workspace)
    print("materials   ", materials)
    print("  handoff.md     ", materials / "handoff.md")
    print("  evidence.md    ", materials / "evidence.md")
    print("  instructions.md", materials / "instructions.md")
    print("report      ", report_path)
    if extra:
        print("note        ", extra)


def _read_failed_report(report_path: Path) -> dict | None:
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if isinstance(report, dict) and report.get("result") == "failed":
        return report
    return None


def _archive_failed_handoff(handoff_dir: Path) -> Path:
    """Move a failed receive directory aside so evidence survives and retry is possible."""
    stamp = now_iso().replace("-", "").replace(":", "")
    archive = handoff_dir.with_name(f"{handoff_dir.name}.failed-{stamp}")
    counter = 1
    while archive.exists():
        archive = handoff_dir.with_name(f"{handoff_dir.name}.failed-{stamp}-{counter}")
        counter += 1
    try:
        handoff_dir.rename(archive)
    except OSError as exc:
        raise ApplyError(f"无法归档上次失败目录: {exc}") from exc
    return archive


def _prepare_retry(handoff_dir: Path, worktree: Path, report_path: Path) -> dict:
    """Only a failed report whose worktree is gone may be retried; never guess."""
    if not handoff_dir.exists():
        return {"result": "not_needed"}
    if not report_path.is_file():
        return {"result": "blocked", "reason": "缺少 receive-report.json，无法确认上次失败"}
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return {"result": "blocked", "reason": f"receive-report.json 不可读: {exc}"}
    if not isinstance(report, dict) or report.get("result") != "failed":
        result = report.get("result") if isinstance(report, dict) else None
        return {"result": "blocked", "reason": f"报告 result={result!r}，--retry 只处理失败目录"}
    if report.get("restored") is True:
        return {"result": "blocked", "reason": "上次工作区已恢复，仅报告未完成；不要 retry，先人工核对现有工作区"}
    if worktree.exists():
        return {"result": "blocked", "reason": "上次创建的 worktree 仍在；先人工确认并清理，再重试"}
    try:
        archive = _archive_failed_handoff(handoff_dir)
    except ApplyError as exc:
        return {"result": "blocked", "reason": str(exc)}
    return {"result": "archived", "archive": archive}


def _print_guard_hook_warning(guard_block: dict) -> None:
    """Make the default no-guard state impossible to miss in the CLI summary."""
    hook = guard_block.get("hook") if isinstance(guard_block.get("hook"), dict) else {}
    if hook.get("blocked_reason") != "worktree_config_disabled":
        return
    print("WARN        ", "守卫钩子未安装：extensions.worktreeConfig 未开启；当前只有手动守卫。")
    if hook.get("enable_command"):
        print("  enable    ", hook["enable_command"])
    print(
        "  下一步    ",
        "加 --enable-worktree-config 重新执行 apply（重复接手不会覆盖代码），"
        "或运行上面的命令后重跑 apply。",
    )


def _repeat_apply(
    bundle: dict,
    handoff: dict,
    repo: Path,
    handoff_dir: Path,
    worktree: Path,
    materials: Path,
    report_path: Path,
    identity: dict,
    before_head: str,
    before_status: dict,
    enable_worktree_config: bool = False,
) -> int:
    failed = _read_failed_report(report_path)
    if failed is not None:
        print("APPLY BLOCKED：该交接目录上次 apply 失败，尚未重新接收；未改动任何文件。")
        print("  目录      ", handoff_dir)
        print("  报告      ", report_path)
        print("  报告状态  ", "不是成功报告（result=failed）")
        print("  失败原因  ", failed.get("error") or "（报告未记录）")
        print("  下一步    ", "确认失败原因已消除后，在同一条 apply 命令后加 --retry；")
        print("             会先把失败目录归档为 *.failed-<时间戳>，再按首次接收重试。")
        return 3
    check = verify_existing_workspace(
        bundle, handoff, repo, worktree, materials, report_path, identity
    )
    if check["result"] != "verified":
        recorded_workspace = ""
        try:
            raw = json.loads(report_path.read_text(encoding="utf-8"))
            recorded_workspace = str((raw.get("scene") or {}).get("workspace") or "")
        except (OSError, json.JSONDecodeError):
            pass
        print("APPLY BLOCKED：目标目录在本次调用开始前已存在，且无法核实归属；未改动任何文件。")
        print("  已有目录  ", handoff_dir)
        print("  报告      ", report_path if report_path.exists() else "（不存在）")
        if recorded_workspace:
            print("  报告记录的工作区", recorded_workspace)
        if (materials / "instructions.md").is_file():
            print("  现有材料  ", materials / "instructions.md")
        print("  原因      ", check.get("reason", check["result"]))
        print("  下一步    ", "先人工确认该目录是否属于本次交接；不要删除或重置它。")
        print("             如确认要继续已有进度，请打开上面的工作区，从材料中的 instructions.md 接着做。")
        print("             如需全新恢复，请换一个 --workspace-root，不要复用这个目录。")
        return 3

    first_report = handoff_dir / "receive-report.first.json"
    try:
        if not first_report.exists():
            write_atomic(first_report, report_path.read_bytes())
    except OSError as exc:
        print("APPLY BLOCKED：无法保留首次接收报告，停止以免覆盖证据。")
        print("  首次报告  ", report_path)
        print("  原因      ", exc)
        print("  下一步    ", "先备份 receive-report.json，再重试；本次未改动工作区。")
        return 3

    workspace = check["workspace"]
    progress = check["progress"]
    after_status = status_sets(repo)
    previous = check["report"]
    guard_block = install_guard(
        bundle,
        handoff,
        workspace,
        materials,
        check["decision"],
        worktree,
        enable_worktree_config,
    )
    material_files = sorted(
        str(path.relative_to(materials)) for path in materials.rglob("*") if path.is_file()
    )
    frozen_hashes, frozen_skipped = _frozen_hashes(workspace, handoff)
    report = {
        "report_version": "agenttransfer.receive.v1",
        "generated_at": now_iso(),
        "result": "success",
        "repeat": True,
        "upgraded_from_version": previous.get("report_version"),
        "first_report": str(first_report),
        "bundle": _bundle_block(bundle),
        "handoff_id": handoff["handoff_id"],
        "validation": previous.get("validation")
        or {
            "zip_structure": "pass",
            "handoff_schema": "pass",
            "manifest_digest": "pass",
            "snapshot_fingerprint": "pass",
        },
        "identity": identity,
        "scene": {
            "decision": check["decision"],
            "reason": "目标工作区在本次调用开始前已存在，包摘要、仓库身份与工作区注册均核实；未重复应用、未重置 HEAD、未覆盖任何文件。",
            "existing_diffs": [],
            "workspace": str(workspace),
            "head": progress["head"],
            "b_original_head_before": before_head,
            "b_original_status_before": before_status,
            "b_original_status_after": after_status,
            "b_original_unchanged": before_status == after_status,
        },
        "worktree": {
            "path": str(worktree) if check["decision"] == "worktree" else None,
            "reused": True,
            "registered": worktree_registered(repo, worktree) if check["decision"] == "worktree" else None,
            "steps": [
                {
                    "layer": "reuse",
                    "result": "pass",
                    "files": [],
                    "detail": "已有工作区原样保留；未执行 apply。",
                }
            ],
        },
        "progress": progress,
        "frozen_tests": frozen_hashes,
        "frozen_tests_skipped": frozen_skipped,
        "guard": guard_block,
        "materials": {
            "path": str(materials),
            "files": material_files,
            "inside_repository": False,
            "git_status_polluted": False,
            "reused": True,
        },
        "next": _next_block(workspace, materials, handoff),
    }
    try:
        write_receive_report(report_path, report)
    except OSError as exc:
        print("APPLY OK（工作区已保留，但报告写入失败）")
        print("  原因      ", exc)
        _print_continue_paths(workspace, materials, report_path, "报告未更新，但工作区与材料未受影响。")
        return 4

    print("APPLY OK（已有接手进度）")
    print("result      ", "success (repeat)")
    print("scene       ", check["decision"], "→", workspace)
    print(
        "progress    ",
        f"commits ahead: {progress['commits_ahead']}; "
        f"staged: {len(progress['staged'])}, unstaged: {len(progress['unstaged'])}, "
        f"untracked: {len(progress['untracked'])}",
    )
    print("B original  ", "unchanged" if before_status == after_status else "CHANGED")
    print(
        "guard       ",
        "compiled" if guard_block["compiled"] else "NOT compiled",
        "| hook",
        "installed" if guard_block["hook"]["installed"] else "not installed",
        "| initial",
        guard_block["initial"].get("result"),
    )
    _print_guard_hook_warning(guard_block)
    print("first report", first_report)
    _print_continue_paths(workspace, materials, report_path)
    print()
    print("下一步：继续使用上面的工作区；把 receive-report.json 读回页面；不要 reset，也不要重新 apply。")
    return 0


def cmd_apply(args: argparse.Namespace) -> int:
    bundle = read_bundle(Path(args.bundle))
    handoff = bundle["handoff"]
    repo = Path(args.repo).resolve()
    enable_worktree_config = bool(getattr(args, "enable_worktree_config", False))
    if not (repo / ".git").exists():
        print("APPLY REFUSED：目标目录不是 Git 仓库:", repo)
        return 3
    info = repo_info(repo)
    identity = check_identity(repo, handoff, info)
    if identity["result"] == "wrong_repository":
        print("APPLY REFUSED：仓库身份不匹配。")
        print("  源根提交：", identity["source_root_commit"])
        print("  本地根提交：", identity["local_root_commits"])
        print("  请重新选择 B 的仓库，或让 A 重新生成交接。")
        return 3
    if identity["result"] == "baseline_missing":
        print("APPLY BLOCKED：仓库相同，但缺少源基线提交。")
        print("  缺少：", identity["source_baseline"])
        print("  请先获取该提交，再重新核对；基线可用前只能查看材料。")
        return 3
    if identity["remote_match"] is False:
        print("WARN：根提交匹配，但 origin URL 归一化后不同；按辅助信息处理，不单独判定身份。")

    before_status = status_sets(repo)
    before_head = info["head"]
    workspace_root = Path(args.workspace_root).resolve() if args.workspace_root else (
        repo.parent / "agenttransfer-workspaces"
    ).resolve()
    try:
        if workspace_root == repo or repo in workspace_root.parents:
            print("APPLY REFUSED：隔离工作区不能建在原仓库内部。")
            return 3
    except ValueError:
        pass
    try:
        workspace_root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print("APPLY REFUSED：无法创建隔离工作区根目录。")
        print("  path  ", workspace_root)
        print("  reason", exc)
        return 4

    handoff_dir = workspace_root / safe_handoff_dir(handoff["handoff_id"])
    worktree = handoff_dir / "worktree"
    materials = handoff_dir / "materials"
    report_path = handoff_dir / "receive-report.json"

    lock_held, lock_path = acquire_apply_lock(workspace_root, handoff["handoff_id"])
    if not lock_held:
        print("APPLY BLOCKED：无法取得该交接工作区的接收锁；未改动任何文件。")
        print("  目标目录  ", handoff_dir)
        print("  锁文件    ", lock_path)
        print("  可能有另一个 apply 正在运行，或上次异常退出留下了锁。")
        print("  下一步    ", "先确认没有其他接收进程；如确认是残留锁，手动删除锁文件后重试。")
        return 3

    try:
        # 目标目录是否在本次调用开始前就存在：在锁内判定，避免并发误判。
        target_existed = handoff_dir.exists()
        retried_from = None
        if target_existed and getattr(args, "retry", False):
            retry = _prepare_retry(handoff_dir, worktree, report_path)
            if retry["result"] == "blocked":
                print("APPLY BLOCKED：--retry 未执行；本次未改动任何文件。")
                print("  目录      ", handoff_dir)
                print("  原因      ", retry["reason"])
                print("  下一步    ", "只在上次 apply 失败且 worktree 已清理时使用 --retry；其余情况按原提示处理。")
                return 3
            if retry["result"] == "archived":
                retried_from = str(retry["archive"])
                print("RETRY       ", "已归档上次失败目录:", retried_from)
            target_existed = False
        if target_existed:
            return _repeat_apply(
                bundle,
                handoff,
                repo,
                handoff_dir,
                worktree,
                materials,
                report_path,
                identity,
                before_head,
                before_status,
                enable_worktree_config,
            )

        exact_diffs = compare_scene_exact(repo, handoff, bundle)
        steps = []
        mode = "existing"
        reason = "现场与交接完全一致，且 B 没有额外未提交改动。"
        if exact_diffs:
            mode = "worktree"
            reason = "现场与交接不同：" + "；".join(exact_diffs[:3]) + (
                "；…" if len(exact_diffs) > 3 else ""
            )
        workspace = repo if mode == "existing" else worktree
        try:
            handoff_dir.mkdir(parents=True, exist_ok=False)
        except FileExistsError:
            print("APPLY BLOCKED：目标目录在取得锁后被其他进程创建；未改动任何文件。")
            print("  已有目录  ", handoff_dir)
            print("  下一步    ", "先人工确认该目录的归属，再决定是否继续使用或换 --workspace-root。")
            return 3
        except OSError as exc:
            print("APPLY FAILED：无法创建交接目录。")
            print("  path  ", handoff_dir)
            print("  reason", exc)
            return 4
        created_worktree = False
        try:
            if mode == "worktree":
                try:
                    run_git(
                        repo,
                        "worktree",
                        "add",
                        "--detach",
                        str(worktree),
                        handoff["git_scene"]["baseline_commit"]["sha"],
                    )
                except GitError as exc:
                    created_worktree = worktree.exists()
                    raise ApplyError(f"创建隔离工作区失败: {exc}") from exc
                created_worktree = True
                steps = apply_worktree_layers(repo, worktree, bundle, handoff, handoff_dir / "apply")
                final_diffs = compare_scene_exact(worktree, handoff, bundle)
                if final_diffs:
                    raise ApplyError("恢复后逐层复核仍不一致: " + "；".join(final_diffs))
            material_files = extract_materials(bundle, workspace, materials, mode, replace=False)
            guard_block = install_guard(
                bundle,
                handoff,
                workspace,
                materials,
                mode,
                worktree,
                enable_worktree_config,
            )
            material_files = sorted(
                str(path.relative_to(materials)) for path in materials.rglob("*") if path.is_file()
            )
        except (GitError, ApplyError, OSError, KeyError) as exc:
            cleanup = {
                "attempted": created_worktree,
                "removed": False,
                "path": str(worktree) if created_worktree else None,
                "reason": None,
            }
            if created_worktree:
                cleanup["removed"] = cleanup_created_worktree(repo, worktree)
                if not cleanup["removed"]:
                    cleanup["reason"] = "工作区不是本次调用注册的 worktree，或删除失败；已保留现场。"
            after_status = status_sets(repo)
            report = {
                "report_version": "agenttransfer.receive.v1",
                "generated_at": now_iso(),
                "result": "failed",
                "repeat": False,
                "bundle": _bundle_block(bundle),
                "handoff_id": handoff["handoff_id"],
                "identity": identity,
                "scene": {
                    "decision": mode,
                    "reason": reason,
                    "workspace": str(workspace),
                    "b_original_head_before": before_head,
                    "b_original_status_before": before_status,
                    "b_original_status_after": after_status,
                    "b_original_unchanged": before_status == after_status,
                },
                "worktree": {
                    "path": str(worktree) if mode == "worktree" else None,
                    "reused": False,
                    "steps": steps,
                },
                "cleanup": cleanup,
                "materials": {"path": str(materials), "files": []},
                "error": str(exc),
                "next": {
                    "action": (
                        "已清理本次调用创建的 worktree；B 原目录未被改动。确认失败原因已消除后可用 --retry 重新接收。"
                        if cleanup["removed"]
                        else "未删除任何已存在的目录；B 原目录未被改动。工作区仍在，--retry 会拒绝执行。"
                    ),
                },
            }
            if retried_from:
                report["retried_from"] = retried_from
            try:
                write_receive_report(report_path, report)
            except OSError as report_exc:
                print("APPLY FAILED：恢复失败，失败报告也无法写入。")
                print("  reason:", exc)
                print("  report error:", report_exc)
                print("  worktree 清理:", "已完成" if cleanup["removed"] else "未完成或未执行")
                print("  B 原目录状态未变:", before_status == after_status)
                print("  请人工检查目录:", handoff_dir)
                return 4
            if cleanup["removed"]:
                print("APPLY FAILED：恢复失败，已清理残留工作区。")
            else:
                print("APPLY FAILED：恢复失败；未删除任何已存在的目录。")
            print("  reason:", exc)
            print("  cleanup:", cleanup)
            print("  B 原目录状态未变:", before_status == after_status)
            print("  report:", report_path)
            if cleanup["removed"]:
                print("  下一步：确认失败原因已消除后，在同一条命令后加 --retry 重新接收。")
            return 4

        try:
            after_status = status_sets(repo)
            frozen_hashes, frozen_skipped = _frozen_hashes(workspace, handoff)
            report = {
                "report_version": "agenttransfer.receive.v1",
                "generated_at": now_iso(),
                "result": "success",
                "repeat": False,
                "bundle": _bundle_block(bundle),
                "handoff_id": handoff["handoff_id"],
                "validation": {
                    "zip_structure": "pass",
                    "handoff_schema": "pass",
                    "manifest_digest": "pass",
                    "snapshot_fingerprint": "pass",
                },
                "identity": identity,
                "scene": {
                    "decision": mode,
                    "reason": reason,
                    "existing_diffs": exact_diffs,
                    "workspace": str(workspace),
                    "head": repo_info(workspace)["head"],
                    "b_original_head_before": before_head,
                    "b_original_status_before": before_status,
                    "b_original_status_after": after_status,
                    "b_original_unchanged": before_status == after_status,
                },
                "worktree": {
                    "path": str(worktree) if mode == "worktree" else None,
                    "reused": False,
                    "registered": worktree_registered(repo, worktree) if mode == "worktree" else None,
                    "steps": steps,
                },
                "frozen_tests": frozen_hashes,
                "frozen_tests_skipped": frozen_skipped,
                "guard": guard_block,
                "missing_layers": mv.from_handoff(handoff),
                "materials": {
                    "path": str(materials),
                    "files": material_files,
                    "inside_repository": False,
                    "git_status_polluted": False,
                },
                "next": _next_block(workspace, materials, handoff),
            }
        except (GitError, KeyError, OSError, TypeError, ValueError) as exc:
            failure = {
                "report_version": "agenttransfer.receive.v1",
                "generated_at": now_iso(),
                "result": "failed",
                "repeat": False,
                "restored": True,
                "bundle": _bundle_block(bundle),
                "handoff_id": handoff["handoff_id"],
                "identity": identity,
                "scene": {
                    "decision": mode,
                    "reason": reason,
                    "workspace": str(workspace),
                },
                "worktree": {
                    "path": str(worktree) if mode == "worktree" else None,
                    "reused": False,
                    "steps": steps,
                },
                "error": f"工作区已恢复，但报告构造失败: {exc}",
                "next": {
                    "action": "工作区已恢复；不要重新 apply，先人工核对工作区与材料，再补记报告。",
                },
            }
            if retried_from:
                failure["retried_from"] = retried_from
            try:
                write_receive_report(report_path, failure)
            except OSError:
                pass
            print("APPLY FAILED：工作区已恢复，但接收报告构造失败；未删除已恢复的工作区。")
            print("  reason:", exc)
            _print_continue_paths(
                workspace,
                materials,
                report_path,
                "报告未完成；工作区与材料已保留，请人工核对后继续，不要重新 apply。",
            )
            return 4
        if retried_from:
            report["retried_from"] = retried_from
        try:
            write_receive_report(report_path, report)
        except OSError as exc:
            print("APPLY OK（工作区已恢复，但报告写入失败）")
            print("  reason:", exc)
            print("  worktree 保留:", workspace.exists())
            _print_continue_paths(workspace, materials, report_path, "报告未写入；工作区与材料已保留，请人工补记。")
            return 4

        print("APPLY OK")
        print("result      ", "success")
        print("identity    ", identity["result"], "(root match:", identity["root_match"],
              ", baseline present:", identity["baseline_present"], ")")
        print("scene       ", mode, "→", workspace)
        print("reason      ", reason)
        for step in steps:
            print("layer       ", step["layer"], "→", step["result"], f"({len(step.get('files', []))} files)")
        print("B original  ", "unchanged" if before_status == after_status else "CHANGED", before_status)
        if retried_from:
            print("retried from", retried_from)
        print(
            "guard       ",
            "compiled" if guard_block["compiled"] else "NOT compiled",
            "| hook",
            "installed" if guard_block["hook"]["installed"] else "not installed",
            "| initial",
            guard_block["initial"].get("result"),
        )
        _print_guard_hook_warning(guard_block)
        _print_continue_paths(workspace, materials, report_path)
        print()
        print("下一步：把 receive-report.json 读回 AgentTransfer.html；在新 TRAE 会话粘贴 instructions.md 的内容，先核对再改代码。")
        return 0
    finally:
        release_apply_lock(lock_path, lock_held)


# ---------------------------------------------------------------------------
# Publish phase-2 data for the static pages
# ---------------------------------------------------------------------------


def cmd_publish(args: argparse.Namespace) -> int:
    payload = {
        "published_at": now_iso(),
        "bundle": load_json(Path(args.bundle_info).resolve()) if args.bundle_info else None,
        "receive": load_json(Path(args.receive_report).resolve()) if args.receive_report else None,
        "first_run": load_json(Path(args.first_run).resolve()) if args.first_run else None,
        "takeover": load_json(Path(args.takeover_result).resolve()) if args.takeover_result else None,
    }
    out = Path(args.out).resolve()
    text = (
        "// Generated by tools/agenttransfer.py publish from real bundle/receive reports.\n"
        "// Do not edit by hand.\n"
        "window.AT_PHASE2 = "
        + json.dumps(payload, ensure_ascii=False, indent=2)
        + ";\n"
    )
    write_atomic(out, text.encode("utf-8"))
    print("published", out)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="AgentTransfer phase 2")
    sub = parser.add_subparsers(dest="command", required=True)

    preview = sub.add_parser("preview", help="生成预览与快照指纹")
    preview.add_argument("--repo", required=True)
    preview.add_argument("--handoff", required=True)
    preview.add_argument("--out", required=True)
    preview.set_defaults(func=cmd_preview)

    export = sub.add_parser("export", help="确认后导出 .agenttransfer")
    export.add_argument("--repo", required=True)
    export.add_argument("--handoff", required=True)
    export.add_argument("--preview", required=True)
    export.add_argument("--confirm", required=True)
    export.add_argument("--target", required=True)
    export.add_argument("--info")
    export.set_defaults(func=cmd_export)

    inspect = sub.add_parser("inspect", help="只读校验并查看接手卡摘要")
    inspect.add_argument("bundle")
    inspect.add_argument("--json", action="store_true")
    inspect.set_defaults(func=cmd_inspect)

    plan = sub.add_parser("plan", help="只读预检：现场一致、可隔离恢复、已有接手进度或阻止")
    plan.add_argument("bundle")
    plan.add_argument("--repo", required=True)
    plan.add_argument("--workspace-root")
    plan.add_argument("--json", action="store_true")
    plan.set_defaults(func=cmd_plan)

    apply = sub.add_parser("apply", help="只读预检、身份核对与三层恢复")
    apply.add_argument("bundle")
    apply.add_argument("--repo", required=True)
    apply.add_argument("--workspace-root")
    apply.add_argument(
        "--retry",
        action="store_true",
        help="仅重试上次失败且 worktree 已清理的接收目录；先归档失败目录，再按首次接收执行",
    )
    apply.add_argument(
        "--enable-worktree-config",
        action="store_true",
        help="必要时开启该仓库的 extensions.worktreeConfig（会修改仓库 config），以便安装守卫钩子",
    )
    apply.set_defaults(func=cmd_apply)

    publish = sub.add_parser("publish", help="生成页面用的第二阶段数据")
    publish.add_argument("--bundle-info")
    publish.add_argument("--receive-report")
    publish.add_argument("--first-run")
    publish.add_argument("--takeover-result")
    publish.add_argument("--out", required=True)
    publish.set_defaults(func=cmd_publish)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except BundleError as exc:
        print("ERROR:", exc)
        return 2
    except GitError as exc:
        print("GIT ERROR:", exc)
        return 2


if __name__ == "__main__":
    sys.exit(main())
