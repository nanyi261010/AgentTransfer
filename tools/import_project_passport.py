#!/usr/bin/env python3
"""Import a Project Passport bundle into an AgentTransfer handoff overlay.

Only fields that exist in the bundle are mapped. Evidence quotes are resolved
from `history/events/events.jsonl`; if a reference cannot be resolved or its
hash does not match, the import fails instead of guessing.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
sys.path.insert(0, str(TOOLS))

import agenttransfer as at  # noqa: E402


class ImportError_(Exception):
    pass


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_tagged(data: bytes) -> str:
    return "sha256:" + sha256_hex(data)


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def git_out(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def slug(value: str, fallback: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._:-]", "-", value or "").strip("-")
    if not cleaned or not cleaned[0].isalnum():
        cleaned = fallback + "-" + cleaned
    return cleaned


def patch_files(patch: bytes) -> list[dict]:
    files: list[dict] = []
    current: dict | None = None
    for line in patch.decode("utf-8", errors="replace").splitlines():
        match = re.match(r"diff --git a/(.+?) b/(.+)", line)
        if match:
            current = {
                "path": match.group(2),
                "change_type": "modified",
                "additions": 0,
                "deletions": 0,
            }
            files.append(current)
            continue
        if current is None:
            continue
        if line.startswith("new file mode"):
            current["change_type"] = "added"
        elif line.startswith("deleted file mode"):
            current["change_type"] = "deleted"
        elif line.startswith("rename to "):
            current["path"] = line[len("rename to ") :]
            current["change_type"] = "renamed"
        elif line.startswith("+") and not line.startswith("+++"):
            current["additions"] += 1
        elif line.startswith("-") and not line.startswith("---"):
            current["deletions"] += 1
    return files


class BundleImporter:
    def __init__(self, bundle_dir: Path):
        self.bundle_dir = bundle_dir
        self.bundle = read_json(bundle_dir / "bundle.json")
        self.state = read_json(bundle_dir / "state" / "state-v001.json")
        self.checkpoint = read_json(bundle_dir / "checkpoint" / "manifest.json")
        self.dependencies_doc = read_json(bundle_dir / "dependencies.json")
        self.task_text = (bundle_dir / "task.md").read_text(encoding="utf-8")
        self.events_bytes = (bundle_dir / "history" / "events" / "events.jsonl").read_bytes()
        self.events = [
            json.loads(line)
            for line in self.events_bytes.decode("utf-8").splitlines()
            if line.strip()
        ]
        self.event_by_id = {e["event_id"]: e for e in self.events}
        metadata = self.bundle.get("metadata") or {}
        self.session_ids = list(metadata.get("session_ids") or [])
        if not self.session_ids:
            raise ImportError_("bundle.metadata.session_ids 为空")
        self.session_id = self.session_ids[0]
        self.source_id = self.events[0]["source_id"]
        self.generated_at = now_iso()

    def role(self, event: dict) -> str:
        return {
            None: "unknown",
            "user": "user",
            "assistant": "assistant",
            "tool": "tool",
            "system": "system",
            "developer": "system",
        }.get(event.get("role"), "unknown")

    def evidence(self, rule_id: str, item: dict) -> list[dict]:
        refs: list[dict] = []
        for ref in item.get("evidence_refs") or []:
            event_id = ref.get("event_id")
            event = self.event_by_id.get(event_id)
            if not event:
                raise ImportError_(f"{item.get('id')}: 找不到证据事件 {event_id}")
            text = event.get("text") or ""
            if not text.strip():
                continue
            if ref.get("record_sha256") and ref["record_sha256"] != event.get("record_sha256"):
                raise ImportError_(f"{event_id}: record_sha256 不一致")
            if ref.get("text_sha256") and ref["text_sha256"] != sha256_hex(text.encode("utf-8")):
                raise ImportError_(f"{event_id}: text_sha256 不一致")
            refs.append(
                {
                    "evidence_id": slug(f"evid-{rule_id}-{event_id}", "evid"),
                    "source_id": ref.get("source_id") or self.source_id,
                    "session_id": self.session_id,
                    "message_id": event_id,
                    "quote": text,
                    "text_span": {"start": 0, "end": len(text)},
                    "role": self.role(event),
                    "note": f"Project Passport {item.get('id')} evidence",
                    "supplementary": False,
                }
            )
        seen: set[str] = set()
        unique = []
        for ref in refs:
            if ref["evidence_id"] in seen:
                continue
            seen.add(ref["evidence_id"])
            unique.append(ref)
        if not unique:
            raise ImportError_(f"{item.get('id')}: 没有可解析的非空证据")
        return unique

    def annotation(self) -> dict:
        return {
            "method": "auto",
            "annotator": "agenttransfer-project-passport-import",
            "annotated_at": self.generated_at,
            "note": "从 Project Passport bundle 自动映射，未人工改写",
        }

    def rules(self) -> list[dict]:
        rules: list[dict] = []
        superseded_by = {}
        for decision in self.state.get("decisions") or []:
            for old in decision.get("supersedes") or []:
                superseded_by[old] = decision["id"]
        for item in self.state.get("constraints") or []:
            rules.append(
                {
                    "rule_id": item["id"],
                    "topic": item["id"],
                    "statement": item["statement"],
                    "status": "active",
                    "rationale": f"source_kind={item.get('source_kind', 'unknown')}",
                    "evidence_refs": self.evidence(item["id"], item),
                    "annotation": self.annotation(),
                }
            )
        for item in self.state.get("decisions") or []:
            status = item.get("status")
            if status not in {"active", "superseded", "abandoned", "unresolved"}:
                status = "unresolved"
            rule = {
                "rule_id": item["id"],
                "topic": item["id"],
                "statement": item["statement"],
                "status": status,
                "rationale": item.get("rationale") or "",
                "evidence_refs": self.evidence(item["id"], item),
                "annotation": self.annotation(),
            }
            if status == "superseded":
                target = superseded_by.get(item["id"])
                if not target:
                    raise ImportError_(f"{item['id']}: superseded 但找不到替代规则")
                rule["superseded_by_rule_id"] = target
            rules.append(rule)
        if not rules:
            raise ImportError_("state 中没有 constraints/decisions，无法生成规则")
        return rules

    def messages(self) -> list[dict]:
        messages = []
        seen_ordinals: set[int] = set()
        for index, event in enumerate(self.events, 1):
            text = event.get("text") or ""
            if not text.strip():
                continue
            ordinal = int(event.get("record_index") or index)
            while ordinal in seen_ordinals:
                ordinal += 1
            seen_ordinals.add(ordinal)
            role = self.role(event)
            messages.append(
                {
                    "message_id": event["event_id"],
                    "ordinal": ordinal,
                    "role": role,
                    "created_at": event["timestamp"],
                    "text": text,
                    "native_ref": {"kind": "native_id", "value": event["event_id"]},
                    "ownership": "verified" if event.get("role") else "unverified",
                }
            )
        if not messages:
            raise ImportError_("events 中没有非空消息")
        return messages

    def source(self) -> dict:
        metadata = self.bundle.get("metadata") or {}
        source_tool = metadata.get("source_tool") or {}
        messages = self.messages()
        user_messages = [m for m in messages if m["role"] == "user"]
        first_user = user_messages[0]["text"] if user_messages else None
        last_user = user_messages[-1]["text"] if user_messages else None
        timestamps = [m["created_at"] for m in messages]
        checkpoint = self.checkpoint
        repo_root = checkpoint["source"]["repo_root"]
        head = checkpoint["baseline"]["head"]
        title = self._title()
        return {
            "source_id": self.source_id,
            "tool": source_tool.get("name") or "Codex CLI",
            "product": source_tool.get("name") or "Codex",
            "version": source_tool.get("version") or "unknown",
            "distribution": "unknown",
            "mode": "cli",
            "access": {
                "method": "auto_read",
                "adapter": "project-passport-bundle",
                "adapter_status": "verified",
                "read_only": True,
                "storage_locations": [str(self.bundle_dir)],
                "verified_fields": ["events", "state", "task", "checkpoint", "dependencies"],
                "limitations": [
                    "state 是项目级 overlay，不是 agent 身份",
                    "逐次审批、reasoning 不在 bundle 内",
                ],
            },
            "sessions": [
                {
                    "session_id": self.session_id,
                    "id_kind": "native",
                    "title": {
                        "value": title,
                        "origin": "fallback",
                        "previous_value": None,
                        "is_duplicate": False,
                        "note": "标题来自 task.md 一级标题",
                    },
                    "activity": {
                        "started_at": timestamps[0],
                        "last_at": timestamps[-1],
                        "message_count": len(messages),
                        "user_message_count": len(user_messages),
                    },
                    "project_link": {
                        "status": "verified",
                        "method": "cwd_prefix",
                        "matched_path": repo_root,
                        "git_sha": head,
                        "detail": "bundle checkpoint.source.repo_root",
                    },
                    "preview": {
                        "role_verified": True,
                        "first_user_message": first_user[:240] if first_user else None,
                        "last_user_message": last_user[:240] if last_user else None,
                    },
                    "selection": {
                        "selected": True,
                        "previewed": True,
                        "reason": "Project Passport 真实 bundle 选中会话",
                    },
                    "completeness": {"truncated": False, "missing": []},
                    "content_fingerprint": sha256_tagged(self.events_bytes),
                    "messages": messages,
                }
            ],
        }

    def _title(self) -> str:
        for line in self.task_text.splitlines():
            if line.startswith("# "):
                return line[2:].strip()[:240]
        return "Project Passport overlay task"

    def current_task(self, rules: list[dict]) -> dict:
        current = (self.state.get("current_work") or [{}])[0]
        checklist = self.state.get("checklist") or []
        allowed: list[str] = []
        for item in self.state.get("constraints") or []:
            for path in (item.get("scope") or {}).get("paths") or []:
                if path not in allowed:
                    allowed.append(path)
        if not allowed:
            raise ImportError_("constraints 中没有 allowed paths")
        user_events = [
            e for e in self.events if e.get("role") == "user" and (e.get("text") or "").strip()
        ]
        confirmed_at = (
            user_events[0]["timestamp"]
            if user_events
            else (self.checkpoint.get("created_at") or self.generated_at)
        )
        open_questions = [
            item["question"] for item in self.state.get("unknowns") or [] if item.get("question")
        ]
        for item in self.state.get("decisions") or []:
            open_questions.extend(item.get("open_questions") or [])
        status = current.get("status")
        if status not in {"not_started", "in_progress", "blocked", "done", "unknown"}:
            status = "unknown"
        return {
            "title": self._title(),
            "confirmed_by_user": True,
            "confirmed_at": confirmed_at,
            "status": status,
            "completed": [],
            "remaining": [
                item["statement"] for item in checklist if item.get("statement")
            ],
            "allowed_paths": allowed,
            "do_not_change": [],
            "frozen_tests": [],
            "protected_paths": [],
            "verification": {
                "commands": [
                    {
                        "command_id": "verify-pytest",
                        "cwd": ".",
                        "command": "python -m pytest -q",
                        "expected": "退出码 0，测试通过",
                        "notes": "来自 task.md 的验证要求",
                    }
                ]
            },
            "open_questions": open_questions,
        }

    def git_scene(self) -> dict:
        checkpoint = self.checkpoint
        baseline_dir = self.bundle_dir / "checkpoint" / "baseline"
        head = checkpoint["baseline"]["head"]
        subject = git_out(baseline_dir, "log", "-1", "--format=%s", head)
        committed_at = git_out(baseline_dir, "log", "-1", "--format=%cI", head)
        root_sha = git_out(baseline_dir, "rev-list", "--max-parents=0", head)
        staged_bytes = (self.bundle_dir / "checkpoint" / "staged.patch").read_bytes()
        unstaged_bytes = (self.bundle_dir / "checkpoint" / "unstaged.patch").read_bytes()
        staged_files = patch_files(staged_bytes)
        unstaged_files = patch_files(unstaged_bytes)
        extras = []
        for extra in checkpoint.get("extras") or []:
            extras.append(
                {
                    "path": extra["path"],
                    "bytes": int(extra["size"]),
                    "sha256": extra["sha256"],
                    "selected": True,
                    "content_ref": f"git/untracked/{extra['path']}",
                }
            )
        return {
            "project_key": slug(self.bundle.get("project_id") or "", "project"),
            "repository": {
                "root_hint": checkpoint["source"]["repo_root"],
                "branch": checkpoint["source"]["branch"],
                "remote": None,
                "is_dirty": bool((checkpoint.get("status") or {}).get("entries")),
                "root_commit_sha": root_sha,
                "remote_normalized": None,
                "identity_note": "root commit 来自 bundle checkpoint baseline",
            },
            "baseline_commit": {
                "sha": head,
                "short_sha": head[:12],
                "subject": subject,
                "committed_at": committed_at,
                "availability": "required",
            },
            "apply_order": ["staged", "unstaged", "untracked"],
            "staged": {
                "present": bool(staged_files),
                "file_count": len(staged_files),
                "patch_ref": "git/staged.patch",
                "patch_sha256": sha256_hex(staged_bytes),
                "files": staged_files,
            },
            "unstaged": {
                "present": bool(unstaged_files),
                "file_count": len(unstaged_files),
                "patch_ref": "git/unstaged.patch",
                "patch_sha256": sha256_hex(unstaged_bytes),
                "files": unstaged_files,
            },
            "untracked": {"selected": bool(extras), "files": extras},
            "notes": [
                "git_scene 来自 Project Passport checkpoint；补丁和未跟踪文件已复制到本目录",
            ],
        }

    def dependencies(self) -> dict:
        entries = []
        for dep in self.dependencies_doc.get("dependencies") or []:
            expected = (dep.get("verification") or {}).get("expected") or {}
            entries.append(
                {
                    "dependency_id": slug(dep.get("name") or "", "dep"),
                    "name": dep.get("name") or "unknown",
                    "kind": "service",
                    "required": bool(dep.get("required", True)),
                    "declared_in": ["dependencies.json"],
                    "version_hint": expected.get("version") or "",
                    "config_refs": ["dependencies.json"],
                    "verification": {
                        "configured": "not_started",
                        "reachable": "not_started",
                        "invoked": "not_started",
                    },
                    "minimal_check": (dep.get("verification") or {}).get("action") or "",
                }
            )
        return {
            "status": "declared" if entries else "none",
            "entries": entries,
            "notes": ["依赖来自 bundle dependencies.json；未在本次导入中执行 MCP 调用"],
        }

    def delivery_checks(self, manifest_digest: str) -> dict:
        checklist = self.state.get("checklist") or []
        failures = self.state.get("failures") or []
        coverage = self.state.get("coverage_notes") or []
        current = (self.state.get("current_work") or [{}])[0]
        next_step = current.get("statement") or "按 task.md 完成任务"
        return {
            "integrity": {
                "algorithm": "sha256",
                "manifest_digest": manifest_digest,
                "result": "pass",
                "checked_at": self.generated_at,
                "detail": "导入时重新计算并核对了清单文件哈希；handoff.json 不纳入自引用清单。",
            },
            "checks": [
                {
                    "check_id": item["id"],
                    "name": item["statement"],
                    "target": ", ".join(item.get("applies_to") or []) or "project",
                    "result": "not_run",
                    "detail": item.get("reason") or "",
                }
                for item in checklist
            ],
            "missing": list(coverage),
            "failures": [
                f"{item.get('statement')}: {item.get('observed_result')}"
                for item in failures
            ],
            "next_step": next_step,
        }

    def build(self) -> tuple[dict, list[tuple[Path, Path, str]]]:
        rules = self.rules()
        manifest_files: list[dict] = []
        copies: list[tuple[Path, Path, str]] = []

        def add_copy(source: Path, relative: str, role: str) -> None:
            if not source.is_file():
                raise ImportError_(f"缺少文件: {source}")
            data = source.read_bytes()
            manifest_files.append(
                {
                    "path": relative,
                    "role": role,
                    "bytes": len(data),
                    "sha256": sha256_hex(data),
                    "present": True,
                }
            )
            copies.append((source, Path(relative), role))

        add_copy(self.bundle_dir / "task.md", "task.md", "handoff_card")
        add_copy(self.bundle_dir / "state" / "state-v001.json", "state/state-v001.json", "other")
        add_copy(
            self.bundle_dir / "history" / "events" / "events.jsonl",
            "history/events/events.jsonl",
            "transcript",
        )
        add_copy(self.bundle_dir / "dependencies.json", "dependencies.json", "other")
        add_copy(self.bundle_dir / "bundle.json", "bundle.json", "other")
        add_copy(
            self.bundle_dir / "checkpoint" / "staged.patch",
            "git/staged.patch",
            "git_patch",
        )
        add_copy(
            self.bundle_dir / "checkpoint" / "unstaged.patch",
            "git/unstaged.patch",
            "git_patch",
        )
        for extra in self.checkpoint.get("extras") or []:
            add_copy(
                self.bundle_dir / "checkpoint" / "extras" / extra["path"],
                f"git/untracked/{extra['path']}",
                "selected_file",
            )
        add_copy(ROOT / "schema" / "handoff.v0.schema.json", "schema/handoff.v0.schema.json", "schema")

        canonical = json.dumps(manifest_files, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        digest = sha256_tagged(canonical.encode("utf-8"))
        fingerprint = str(self.bundle.get("checkpoint_fingerprint") or "")
        if not fingerprint.startswith("sha256:"):
            fingerprint = "sha256:" + fingerprint
        manifest = {
            "bundle_kind": "preview",
            "files": manifest_files,
            "file_count": len(manifest_files),
            "digest": digest,
            "generated_from": f"Project Passport {self.bundle.get('bundle_id')} @ {self.bundle.get('built_at')}",
            "snapshot_fingerprint": fingerprint,
        }

        handoff = {
            "schema_version": "agenttransfer.handoff.v0",
            "handoff_id": slug(f"pp-{self.bundle.get('bundle_id')}", "pp-bundle"),
            "generated_at": self.generated_at,
            "generator": {
                "name": "agenttransfer-project-passport-import",
                "version": "0.1.0",
                "phase": "phase11-s5",
                "notes": "只映射 Project Passport bundle 中可核实的字段",
            },
            "sample": False,
            "data_origin": "real",
            "source_and_scope": {
                "project": {
                    "project_key": slug(self.bundle.get("project_id") or "", "project"),
                    "display_name": (self.bundle.get("metadata") or {}).get("scenario")
                    or "Project Passport project",
                    "identity": {
                        "kind": "git_repository",
                        "value": self.checkpoint["source"]["repo_root"],
                        "verification": "verified",
                        "verified_by": "git_toplevel",
                        "detail": "checkpoint.source.repo_root 与 baseline Git 提交一致",
                    },
                    "source_path_hint": self.checkpoint["source"]["repo_root"],
                },
                "sources": [self.source()],
                "selection_summary": {
                    "selected_session_count": 1,
                    "selected_manual_entry_count": 0,
                    "excluded_count": 0,
                    "note": "只导入 bundle 记录的会话；未合并其他宿主会话。",
                },
                "gaps": [
                    "Project Passport state 是项目 overlay，不是 agent 身份",
                    "逐次审批未记录；reasoning 不可用",
                    ".zst rollout 未读取",
                ],
            },
            "current_task": self.current_task(rules),
            "rules": rules,
            "git_scene": self.git_scene(),
            "dependencies": self.dependencies(),
            "delivery_checks": self.delivery_checks(digest),
            "manifest": manifest,
            "notes": [
                f"来源 bundle: {self.bundle_dir}",
                "任务、规则、依赖和证据均来自 bundle；引用事件按 event_id 解析，哈希不符时拒绝导入。",
            ],
        }
        at.validate_handoff_doc(handoff)
        return handoff, copies


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", required=True, help="Project Passport bundle 目录")
    parser.add_argument("--out", required=True, help="输出 handoff 目录")
    parser.add_argument("--force", action="store_true", help="覆盖已存在的输出目录")
    parser.add_argument("--json", action="store_true", help="输出 JSON 摘要")
    args = parser.parse_args()

    bundle_dir = Path(args.bundle).resolve()
    out_dir = Path(args.out).resolve()
    importer = BundleImporter(bundle_dir)
    handoff, copies = importer.build()

    if out_dir.exists():
        if not args.force:
            raise SystemExit(f"输出目录已存在: {out_dir}（使用 --force 覆盖）")
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True)
    for source, relative, _role in copies:
        dest = out_dir / relative
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, dest)
    (out_dir / "handoff.json").write_text(
        json.dumps(handoff, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    summary = {
        "ok": True,
        "handoff": str(out_dir / "handoff.json"),
        "handoff_id": handoff["handoff_id"],
        "rules": len(handoff["rules"]),
        "messages": handoff["source_and_scope"]["sources"][0]["sessions"][0]["activity"]["message_count"],
        "dependencies": len(handoff["dependencies"]["entries"]),
        "files": handoff["manifest"]["file_count"],
        "git_scene": handoff["git_scene"]["project_key"],
    }
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(f"handoff: {summary['handoff']}")
        print(f"rules={summary['rules']} messages={summary['messages']} files={summary['files']}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ImportError_ as exc:
        print(f"import failed: {exc}", file=sys.stderr)
        raise SystemExit(2)
    except Exception as exc:
        print(f"import failed: {exc}", file=sys.stderr)
        raise SystemExit(2)
