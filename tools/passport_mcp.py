"""Read + capture MCP bridge for an Agent Passport (phase 14; S3-3).

The server exposes the captured Passport as read-only MCP tools over stdio, plus
one explicit write tool (``agenttransfer_capture``) that lets the agent being
handed off submit its own task/decisions/evidence. Capture always creates a NEW
Passport outside the repository, marks ``conversation=partial`` and keeps
``decided`` vs ``inferred`` decisions distinguishable. It never creates host
sessions, never executes tools, and never calls a model.

Run:
  python tools/passport_mcp.py --passport <passport-dir>
  python tools/passport_mcp.py --passport <passport-dir> --debug
  python tools/passport_mcp.py --passport <old-path> --passport-id <id>
  python tools/passport_mcp.py --passport <passport-dir> --check

When --passport no longer exists, --passport-id lets the server fall back to the
last local path recorded by the desktop app. If neither resolves, the server
fails closed instead of guessing.

MCP hosts start this process and speak JSON-RPC 2.0 (JSONL) over stdin/stdout.
Logs go to stderr only. --check prints one JSON object and exits without
reading stdin, so host config writers can verify an entry end to end.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import context_filter as cf  # noqa: E402
import context_history as ch  # noqa: E402
import dev_memory as dm  # noqa: E402
import passport as passport_cli  # noqa: E402
import passport_common as pc  # noqa: E402

SERVER_NAME = "agenttransfer-passport"
SERVER_VERSION = "0.1.2"
SUPPORTED_PROTOCOLS = ("2024-11-05", "2025-03-26", "2025-06-18")
DEFAULT_MAX_BYTES = 262_144
MAX_TEXT_CHARS = 20_000
MAX_EXCERPT_CHARS = 600
MAX_PAGE = 100
RESUME_PROMPT_NAME = "resume_passport_session"
RESUME_PROMPT_TEXT = """请调用 agenttransfer-passport MCP 工具，按以下顺序读取当前 Agent Passport 现场：

1. passport_get_manifest：确认来源宿主、agent 身份、保真度和缺失层。
2. passport_get_task：读取任务状态、已完成/剩余、允许路径、冻结测试和验证命令。
3. passport_list_turns：先看会话拓扑，不要一次读完；按需分页。
4. 需要细节时再调用 passport_get_turn、passport_get_tool_call、passport_get_rules、passport_get_evidence 或 passport_get_runtime。

规则：
- 缺失内容按 unavailable / partial 处理，不要根据消息猜测补齐。
- 不要执行原 agent 的工具调用；不要修改 Passport；不要创建宿主原生会话。
- 引用证据时给出 turn_id、call_id、evidence_id 或 source/session/message 坐标。

读完后向我汇报：当前任务状态、卡点、下一步执行计划，以及你实际读过的坐标。"""


class PassportMcpError(RuntimeError):
    def __init__(self, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.details = details or {}


def _log(message: str) -> None:
    print(f"[passport-mcp] {message}", file=sys.stderr, flush=True)


def _clip(text: str, limit: int = MAX_TEXT_CHARS) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit], True


def _excerpt(text: str, query: str, radius: int = 180) -> str:
    lower = text.lower()
    index = lower.find(query.lower())
    if index < 0:
        return _clip(text, MAX_EXCERPT_CHARS)[0]
    start = max(0, index - radius)
    end = min(len(text), index + len(query) + radius)
    value = text[start:end].replace("\r", " ").replace("\n", " ")
    value = " ".join(value.split())
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(text) else ""
    return prefix + value + suffix


def _tool(name: str, description: str, properties: dict | None = None, required: list[str] | None = None) -> dict:
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": properties or {},
            "required": required or [],
            "additionalProperties": False,
        },
    }


TOOL_DEFS = [
    _tool(
        "passport_get_manifest",
        "Read Passport manifest and agent identity: source host, fidelity, missing layers, model, and agent id. Start here.",
    ),
    _tool(
        "passport_get_task",
        "Read the captured task state: title, status, completed, remaining, allowed paths, frozen tests, verification commands. If unavailable, do not infer.",
    ),
    _tool(
        "passport_search_messages",
        "Plain substring search across captured message content and tool result excerpts, with optional filters (session_id, role, start_time, end_time, filename), surrounding context_rounds and a bounded response budget (max_tokens, default 2000). Returns coordinates and excerpts with next_offset, never a synthesized summary.",
        {
            "query": {"type": "string", "minLength": 1},
            "limit": {"type": "integer", "minimum": 1, "maximum": MAX_PAGE},
            "offset": {"type": "integer", "minimum": 0},
            "session_id": {"type": "string"},
            "role": {"type": "string"},
            "start_time": {"type": "string"},
            "end_time": {"type": "string"},
            "filename": {"type": "string"},
            "max_chars": {"type": "integer", "minimum": 40, "maximum": 4000},
            "context_rounds": {"type": "integer", "minimum": 0, "maximum": 12},
            "max_tokens": {"type": "integer", "minimum": 120, "maximum": 2000},
        },
        ["query"],
    ),
    _tool(
        "passport_list_turns",
        "List captured turns with turn_id, role, timestamp, tool_call_ids and native_ref. Use limit/offset/role; set include_preview=true for a short preview. Use passport_get_turn for full content.",
        {
            "limit": {"type": "integer", "minimum": 1, "maximum": MAX_PAGE},
            "offset": {"type": "integer", "minimum": 0},
            "role": {
                "type": "string",
                "enum": ["all", "user", "assistant", "tool", "system", "unknown"],
            },
            "include_preview": {"type": "boolean"},
            "session_id": {"type": "string"},
            "start_time": {"type": "string"},
            "end_time": {"type": "string"},
        },
    ),
    _tool(
        "passport_get_turn",
        "Read one captured turn by turn_id, including message content and tool call arguments. Long messages support paged reading via offset/max_chars with a bounded max_tokens response budget; tool results are excerpts by default.",
        {
            "turn_id": {"type": "string", "minLength": 1},
            "include_tool_results": {"type": "boolean"},
            "offset": {"type": "integer", "minimum": 0},
            "max_chars": {"type": "integer", "minimum": 200, "maximum": 20000},
            "max_tokens": {"type": "integer", "minimum": 120, "maximum": 2000},
        },
        ["turn_id"],
    ),
    _tool(
        "passport_get_context",
        "Read neighboring turns in the same session around a message/turn id (before/after) plus bounded content, for resolving short referential replies and corrections.",
        {
            "turn_id": {"type": "string"},
            "message_id": {"type": "string"},
            "before": {"type": "integer", "minimum": 0, "maximum": 12},
            "after": {"type": "integer", "minimum": 0, "maximum": 12},
            "max_chars": {"type": "integer", "minimum": 40, "maximum": 4000},
            "max_tokens": {"type": "integer", "minimum": 120, "maximum": 2000},
        },
    ),
    _tool(
        "passport_get_tool_call",
        "Read one tool call by call_id, including arguments, status, approval, result excerpt/ref and optional bounded full result (include_result=true).",
        {
            "call_id": {"type": "string", "minLength": 1},
            "include_result": {"type": "boolean"},
        },
        ["call_id"],
    ),
    _tool(
        "passport_get_rules",
        "Read captured decisions/rules with statuses active, superseded, abandoned, unresolved. Do not reactivate superseded or abandoned rules.",
    ),
    _tool(
        "passport_get_evidence",
        "Read evidence index entries with evidence_id, source/session/message coordinates and quote. Filter by evidence_id/source_id/session_id/message_id; paginate with limit/offset.",
        {
            "evidence_id": {"type": "string"},
            "source_id": {"type": "string"},
            "session_id": {"type": "string"},
            "message_id": {"type": "string"},
            "limit": {"type": "integer", "minimum": 1, "maximum": MAX_PAGE},
            "offset": {"type": "integer", "minimum": 0},
        },
    ),
    _tool(
        "passport_get_runtime",
        "Read runtime fidelity: git snapshot status, env variable names only, processes/open files/terminal availability, dependency manifests. Large diffs are omitted.",
    ),
    _tool(
        "passport_read_file",
        "Read a bounded UTF-8 file inside the Passport with path and optional max_bytes. Absolute paths and traversal are rejected; use forward-slash relative paths.",
        {
            "path": {"type": "string", "minLength": 1},
            "max_bytes": {
                "type": "integer",
                "minimum": 1,
                "maximum": DEFAULT_MAX_BYTES,
            },
        },
        ["path"],
    ),
    _tool(
        "agenttransfer_capture",
        "Write-side self-report: submit YOUR OWN task, decisions, next_steps and evidence when you are the agent being handed off. The process captures the current Git scene itself and creates a NEW Passport (the attached Passport is never modified). conversation stays partial because no native session is captured. You MUST set attribution=decided only for decisions you actually made; use inferred for deductions. Never fabricate decisions or evidence.",
        {
            "task": {
                "type": "object",
                "additionalProperties": False,
                "required": ["title"],
                "properties": {
                    "title": {"type": "string", "minLength": 1},
                    "status": {
                        "type": "string",
                        "enum": [
                            "not_started",
                            "in_progress",
                            "blocked",
                            "done",
                            "unknown",
                        ],
                    },
                    "completed": {
                        "type": "array",
                        "items": {"type": "string", "minLength": 1},
                    },
                    "remaining": {
                        "type": "array",
                        "items": {"type": "string", "minLength": 1},
                    },
                    "open_questions": {
                        "type": "array",
                        "items": {"type": "string", "minLength": 1},
                    },
                    "allowed_paths": {
                        "type": "array",
                        "items": {"type": "string", "minLength": 1},
                    },
                    "do_not_change": {
                        "type": "array",
                        "items": {"type": "string", "minLength": 1},
                    },
                    "frozen_tests": {
                        "type": "array",
                        "items": {"type": "string", "minLength": 1},
                    },
                    "verification": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "commands": {
                                "type": "array",
                                "items": {
                                    "oneOf": [
                                        {"type": "string", "minLength": 1},
                                        {
                                            "type": "object",
                                            "additionalProperties": False,
                                            "required": ["command"],
                                            "properties": {
                                                "command": {
                                                    "type": "string",
                                                    "minLength": 1,
                                                },
                                                "expected": {
                                                    "type": "string"
                                                },
                                            },
                                        },
                                    ]
                                },
                            }
                        },
                    },
                },
            },
            "decisions": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["statement", "attribution"],
                    "properties": {
                        "statement": {"type": "string", "minLength": 1},
                        "attribution": {
                            "type": "string",
                            "enum": ["decided", "inferred"],
                        },
                        "rationale": {"type": "string"},
                        "evidence_refs": {
                            "type": "array",
                            "items": {"type": "string", "minLength": 1},
                        },
                    },
                },
            },
            "next_steps": {
                "type": "array",
                "items": {"type": "string", "minLength": 1},
            },
            "evidence": {
                "type": "array",
                "items": {
                    "oneOf": [
                        {"type": "string", "minLength": 1},
                        {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["quote"],
                            "properties": {
                                "evidence_id": {
                                    "type": "string",
                                    "minLength": 1,
                                    "maxLength": 64,
                                },
                                "quote": {"type": "string", "minLength": 1},
                                "note": {"type": "string"},
                            },
                        },
                    ]
                },
            },
        },
        ["task"],
    ),
]


PROMPT_DEFS = [
    {
        "name": RESUME_PROMPT_NAME,
        "description": "Inject a first-turn instruction that makes the host agent read manifest, task, turns and rules progressively.",
        "arguments": [],
    }
]


class PassportTools:
    def __init__(
        self,
        passport: Path,
        max_bytes: int = DEFAULT_MAX_BYTES,
        capture_out: str | Path | None = None,
        capture_repo: str | Path | None = None,
    ):
        self.passport = Path(passport).resolve()
        self.max_bytes = max(1, min(int(max_bytes), DEFAULT_MAX_BYTES))
        self.capture_out = Path(capture_out) if capture_out else None
        self.capture_repo = Path(capture_repo) if capture_repo else None
        self._turns: list[dict] | None = None

    # -- source helpers -------------------------------------------------

    def _load_json(self, relative: str) -> dict:
        path = pc.passport_path(self.passport, relative)
        if not path.is_file():
            return {"status": "unavailable", "path": relative}
        try:
            document = pc.read_json(path)
        except (OSError, pc.PassportError) as exc:
            return {"status": "unavailable", "path": relative, "error": str(exc)}
        return document

    def _turns_list(self) -> list[dict]:
        if self._turns is None:
            path = pc.passport_path(self.passport, pc.TURNS_PATH)
            if not path.is_file():
                raise PassportMcpError("turns_unavailable", "Passport 没有 session/turns.jsonl。")
            self._turns = pc.read_jsonl(path)
        return self._turns

    def _find_turn(self, turn_id: str) -> dict:
        for turn in self._turns_list():
            if turn.get("turn_id") == turn_id:
                return turn
        raise PassportMcpError("turn_not_found", f"没有 turn_id={turn_id} 的记录。")

    def _find_call(self, call_id: str) -> tuple[dict, dict, int]:
        matches = []
        for turn in self._turns_list():
            for call in turn.get("tool_calls") or []:
                if isinstance(call, dict) and call.get("call_id") == call_id:
                    matches.append((turn, call))
        if not matches:
            raise PassportMcpError("tool_call_not_found", f"没有 call_id={call_id} 的工具调用。")
        turn, call = matches[0]
        return turn, call, len(matches)

    def _result_text(self, call: dict) -> tuple[str | None, str, bool]:
        ref = call.get("result_ref")
        if isinstance(ref, str) and ref:
            try:
                path = pc.passport_path(self.passport, ref)
            except pc.PassportError as exc:
                return None, f"result_ref_rejected: {exc}", False
            if path.is_file():
                try:
                    size = path.stat().st_size
                    data = path.read_bytes()[: self.max_bytes]
                    text = data.decode("utf-8", errors="replace")
                    return text, "result_ref", size > len(data)
                except OSError as exc:
                    return None, f"result_ref_unreadable: {exc}", False
            return None, "result_ref_missing", False
        excerpt = call.get("result_excerpt")
        if isinstance(excerpt, str) and excerpt:
            return excerpt, "result_excerpt", False
        return None, "none", False

    def _call_summary(self, call: dict, include_result: bool = False) -> dict:
        payload = {
            "call_id": call.get("call_id"),
            "name": call.get("name"),
            "arguments": call.get("arguments"),
            "status": call.get("status"),
            "approval": call.get("approval"),
            "result_excerpt": call.get("result_excerpt"),
            "result_ref": call.get("result_ref"),
            "result_source": call.get("result_source"),
            "result_native_ref": call.get("result_native_ref"),
            "exit_code": call.get("exit_code"),
        }
        if include_result:
            text, source, truncated = self._result_text(call)
            payload["result_text"] = text
            payload["result_text_source"] = source
            payload["result_text_truncated"] = truncated
        return payload

    # -- tools ----------------------------------------------------------

    def get_manifest(self) -> dict:
        manifest = self._load_json("manifest.json")
        agent = self._load_json("agent.json")
        return {
            "status": "available" if manifest.get("status") != "unavailable" else "unavailable",
            "passport": str(self.passport),
            "manifest": manifest,
            "agent": agent,
        }

    def get_task(self) -> dict:
        task = self._load_json("memory/task.json")
        status = task.get("status") if isinstance(task, dict) else "unavailable"
        return {"status": status or "available", "passport": str(self.passport), "task": task}

    def _records(self) -> list[dict]:
        if not hasattr(self, "_records_cache") or self._records_cache is None:
            self._records_cache = ch.build_records(ch.load_snapshot(self.passport))
        return self._records_cache

    def search_messages(
        self,
        query: str,
        limit: int = 20,
        offset: int = 0,
        *,
        session_id: str | None = None,
        role: str | None = None,
        start_time: str | None = None,
        end_time: str | None = None,
        filename: str | None = None,
        max_chars: int = MAX_EXCERPT_CHARS,
        context_rounds: int = 0,
        max_tokens: int = 2000,
    ) -> dict:
        if not isinstance(query, str) or not query.strip():
            raise PassportMcpError("invalid_query", "query 必须是非空字符串。")
        try:
            result = ch.search_records(
                self._records(),
                query,
                limit=limit,
                offset=offset,
                session_id=session_id,
                role=role,
                start_time=start_time,
                end_time=end_time,
                filename=filename,
                max_chars=max_chars,
                context_rounds=context_rounds,
                max_tokens=max_tokens,
            )
        except (TypeError, ValueError) as exc:
            raise PassportMcpError("invalid_arguments", str(exc)) from exc
        # Preserve legacy field names / call coordinates on hits.
        records_by_id = {record["id"]: record for record in self._records()}
        for hit in result.get("matches") or []:
            record = records_by_id.get(hit.get("id"))
            if not record:
                continue
            if record["role"] == "tool" or record["has_tool_calls"]:
                lowered = query.lower()
                call = next(
                    (
                        item
                        for item in record.get("tool_calls") or []
                        if isinstance(item, dict)
                        and lowered in json.dumps(item.get("arguments"), ensure_ascii=False).lower()
                    ),
                    None,
                )
                if call:
                    hit["field"] = "tool_arguments"
                    hit["call_id"] = call.get("call_id")
                    hit["name"] = call.get("name")
                else:
                    hit["field"] = "tool_result_excerpt"
                    first_call = next(
                        (item for item in record.get("tool_calls") or [] if isinstance(item, dict)),
                        {},
                    )
                    hit["call_id"] = first_call.get("call_id")
                    hit["name"] = first_call.get("name")
            hit["native_ref"] = record.get("native_ref")
        return result

    def list_turns(
        self,
        limit: int = 20,
        offset: int = 0,
        role: str = "all",
        include_preview: bool = False,
        *,
        session_id: str | None = None,
        start_time: str | None = None,
        end_time: str | None = None,
    ) -> dict:
        limit = max(1, min(int(limit), MAX_PAGE))
        offset = max(0, int(offset))
        turns = self._turns_list()
        if role and role != "all":
            turns = [turn for turn in turns if turn.get("role") == role]
        if session_id:
            turns = [turn for turn in turns if str(turn.get("session_id") or "") == session_id]
        if start_time:
            turns = [turn for turn in turns if str(turn.get("created_at") or "") >= start_time]
        if end_time:
            turns = [turn for turn in turns if str(turn.get("created_at") or "") <= end_time]
        items = []
        for turn in turns[offset : offset + limit]:
            item = {
                "turn_id": turn.get("turn_id"),
                "ordinal": turn.get("ordinal"),
                "role": turn.get("role"),
                "created_at": turn.get("created_at"),
                "session_id": turn.get("session_id"),
                "content_chars": len(turn.get("content") or ""),
                "tool_call_ids": [
                    call.get("call_id")
                    for call in turn.get("tool_calls") or []
                    if isinstance(call, dict)
                ],
                "native_ref": turn.get("native_ref"),
            }
            if include_preview:
                preview, truncated = _clip(turn.get("content") or "", 240)
                item["preview"] = preview
                item["preview_truncated"] = truncated
            items.append(item)
        return {
            "status": "available",
            "total": len(turns),
            "offset": offset,
            "limit": limit,
            "role": role,
            "turns": items,
        }

    def get_turn(
        self,
        turn_id: str,
        include_tool_results: bool = False,
        *,
        offset: int = 0,
        max_chars: int | None = None,
        max_tokens: int | None = None,
    ) -> dict:
        turn = self._find_turn(turn_id)
        tool_calls = [
            self._call_summary(call, include_tool_results)
            for call in turn.get("tool_calls") or []
            if isinstance(call, dict)
        ]
        if offset or max_chars is not None or max_tokens is not None:
            try:
                page = ch.read_turn_page(
                    self._records(),
                    turn_id,
                    offset=offset,
                    max_chars=max_chars or MAX_TEXT_CHARS,
                    max_tokens=max_tokens or 2000,
                )
            except (KeyError, ValueError) as exc:
                raise PassportMcpError("turn_not_found", f"无法读取 turn_id={turn_id}。") from exc
            page["native_ref"] = turn.get("native_ref")
            page["tool_calls"] = tool_calls
            return page
        content = turn.get("content") or ""
        clipped, truncated = _clip(content, MAX_TEXT_CHARS)
        return {
            "status": "available",
            "turn_id": turn.get("turn_id"),
            "ordinal": turn.get("ordinal"),
            "role": turn.get("role"),
            "created_at": turn.get("created_at"),
            "content": clipped,
            "content_chars": len(content),
            "content_truncated": truncated,
            "content_sha256": ch.sha256_text(content),
            "content_range": [0, len(clipped)],
            "native_ref": turn.get("native_ref"),
            "tool_calls": tool_calls,
        }

    def get_context(
        self,
        turn_id: str | None = None,
        message_id: str | None = None,
        before: int = 2,
        after: int = 2,
        max_chars: int = 1500,
        max_tokens: int = 2000,
    ) -> dict:
        try:
            return ch.turn_context(
                self._records(),
                turn_id=turn_id,
                message_id=message_id,
                before=max(0, min(int(before), 12)),
                after=max(0, min(int(after), 12)),
                max_chars=max(40, min(int(max_chars), 4000)),
                max_tokens=max(120, min(int(max_tokens), 2000)),
            )
        except KeyError as exc:
            raise PassportMcpError(
                "turn_not_found", f"没有找到消息: {turn_id or message_id}", {"id": turn_id or message_id}
            ) from exc
        except (TypeError, ValueError) as exc:
            raise PassportMcpError("invalid_arguments", str(exc)) from exc

    def get_tool_call(self, call_id: str, include_result: bool = False) -> dict:
        turn, call, duplicates = self._find_call(call_id)
        payload = {
            "status": "available",
            "turn_id": turn.get("turn_id"),
            "role": turn.get("role"),
            "native_ref": turn.get("native_ref"),
            "duplicate_count": duplicates,
        }
        payload.update(self._call_summary(call, include_result))
        return payload

    def get_rules(self) -> dict:
        decisions = self._load_json("memory/decisions.json")
        rules = self._load_json("policy/rules.json")
        available = [
            document
            for document in (decisions, rules)
            if isinstance(document, dict) and document.get("status") != "unavailable"
        ]
        return {
            "status": "available" if available else "unavailable",
            "passport": str(self.passport),
            "decisions": decisions,
            "rules": rules,
        }

    def get_evidence(
        self,
        evidence_id: str | None = None,
        source_id: str | None = None,
        session_id: str | None = None,
        message_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict:
        document = self._load_json("memory/evidence.json")
        entries = document.get("evidence") if isinstance(document, dict) else None
        if not isinstance(entries, list):
            return {"status": "unavailable", "document": document}
        filtered = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if evidence_id and entry.get("evidence_id") != evidence_id:
                continue
            if source_id and entry.get("source_id") != source_id:
                continue
            if session_id and entry.get("session_id") != session_id:
                continue
            if message_id and entry.get("message_id") != message_id:
                continue
            filtered.append(entry)
        limit = max(1, min(int(limit), MAX_PAGE))
        offset = max(0, int(offset))
        return {
            "status": document.get("status") or "available",
            "counts": document.get("counts"),
            "total": len(filtered),
            "offset": offset,
            "limit": limit,
            "evidence": filtered[offset : offset + limit],
        }

    def get_runtime(self) -> dict:
        git = self._load_json("runtime/git/baseline.json")
        if isinstance(git, dict):
            for key in ("diff", "patch"):
                value = git.get(key)
                if isinstance(value, str) and len(value) > 2000:
                    git[key] = {"omitted": True, "chars": len(value)}
        env = self._load_json("runtime/env.json")
        if isinstance(env, dict):
            variables = env.get("variables")
            if isinstance(variables, list):
                env["variables"] = [
                    {key: value for key, value in item.items() if key.lower() not in ("value", "val")}
                    if isinstance(item, dict)
                    else item
                    for item in variables
                ]
            elif isinstance(variables, dict):
                env["variables"] = {
                    name: (
                        {key: value for key, value in item.items() if key.lower() not in ("value", "val")}
                        if isinstance(item, dict)
                        else item
                    )
                    for name, item in variables.items()
                }
        parts = {
            "dependencies": self._load_json("runtime/dependencies.json"),
            "git": git,
            "env": env,
            "processes": self._load_json("runtime/processes.json"),
            "open_files": self._load_json("runtime/open_files.json"),
            "terminal": self._load_json("runtime/terminal.json"),
        }
        missing = [
            name
            for name, document in parts.items()
            if isinstance(document, dict) and document.get("status") == "unavailable"
        ]
        return {
            "status": "partial" if missing else "available",
            "missing": missing,
            **parts,
        }

    def read_file(self, path: str, max_bytes: int | None = None) -> dict:
        if not isinstance(path, str) or not path:
            raise PassportMcpError("invalid_path", "path 必须是非空字符串。")
        try:
            target = pc.passport_path(self.passport, path)
        except pc.PassportError as exc:
            raise PassportMcpError("unsafe_path", str(exc), {"path": path}) from exc
        if not target.is_file():
            raise PassportMcpError("file_not_found", f"Passport 内没有文件: {path}", {"path": path})
        limit = self.max_bytes if max_bytes is None else max(1, min(int(max_bytes), self.max_bytes))
        try:
            size = target.stat().st_size
            data = target.read_bytes()[:limit]
        except OSError as exc:
            raise PassportMcpError("read_failed", f"读取失败: {exc}", {"path": path}) from exc
        if b"\x00" in data[:4096]:
            raise PassportMcpError("not_text_file", "文件看起来是二进制。", {"path": path})
        return {
            "status": "available",
            "path": path,
            "bytes": size,
            "bytes_read": len(data),
            "truncated": size > len(data),
            "text": data.decode("utf-8", errors="replace"),
        }

    def capture(self, arguments: dict) -> dict:
        """Create a new self-report Passport; never modify the served Passport."""
        if self.capture_out is not None:
            out = self.capture_out
        else:
            manifest = self._load_json("manifest.json")
            passport_id = (
                manifest.get("passport_id")
                if isinstance(manifest, dict)
                else None
            )
            out = passport_cli.default_capture_out(passport_id)
        try:
            resolved_out = Path(out).resolve()
            if resolved_out == self.passport or resolved_out.is_relative_to(
                self.passport
            ):
                raise PassportMcpError(
                    "capture_out_conflict",
                    "采集输出目录不能位于当前 Passport 内。",
                    {"out": str(resolved_out), "passport": str(self.passport)},
                )
        except ValueError:
            pass
        try:
            return passport_cli.capture_self_report(
                out,
                task=arguments.get("task"),
                decisions=arguments.get("decisions"),
                next_steps=arguments.get("next_steps"),
                evidence=arguments.get("evidence"),
                repo=self.capture_repo,
            )
        except passport_cli.CaptureError as exc:
            raise PassportMcpError(exc.code, exc.message, exc.details) from exc

    def call(self, name: str, arguments: dict) -> dict:
        args = arguments or {}
        if not isinstance(args, dict):
            raise PassportMcpError("invalid_arguments", "tool arguments 必须是对象。")
        if name == "passport_get_manifest":
            return self.get_manifest()
        if name == "passport_get_task":
            return self.get_task()
        if name == "passport_search_messages":
            return self.search_messages(
                args.get("query", ""),
                int(args.get("limit", 20)),
                int(args.get("offset", 0)),
                session_id=args.get("session_id"),
                role=args.get("role"),
                start_time=args.get("start_time"),
                end_time=args.get("end_time"),
                filename=args.get("filename"),
                max_chars=int(args.get("max_chars", MAX_EXCERPT_CHARS)),
                context_rounds=int(args.get("context_rounds", 0)),
                max_tokens=int(args.get("max_tokens", 2000)),
            )
        if name == "passport_list_turns":
            return self.list_turns(
                int(args.get("limit", 20)),
                int(args.get("offset", 0)),
                str(args.get("role", "all")),
                bool(args.get("include_preview", False)),
                session_id=args.get("session_id"),
                start_time=args.get("start_time"),
                end_time=args.get("end_time"),
            )
        if name == "passport_get_turn":
            return self.get_turn(
                str(args.get("turn_id", "")),
                bool(args.get("include_tool_results", False)),
                offset=int(args.get("offset", 0)),
                max_chars=int(args["max_chars"]) if args.get("max_chars") is not None else None,
                max_tokens=int(args["max_tokens"]) if args.get("max_tokens") is not None else None,
            )
        if name == "passport_get_context":
            return self.get_context(
                turn_id=args.get("turn_id"),
                message_id=args.get("message_id"),
                before=int(args.get("before", 2)),
                after=int(args.get("after", 2)),
                max_chars=int(args.get("max_chars", 1500)),
                max_tokens=int(args.get("max_tokens", 2000)),
            )
        if name == "passport_get_tool_call":
            return self.get_tool_call(str(args.get("call_id", "")), bool(args.get("include_result", False)))
        if name == "passport_get_rules":
            return self.get_rules()
        if name == "passport_get_evidence":
            return self.get_evidence(
                args.get("evidence_id"),
                args.get("source_id"),
                args.get("session_id"),
                args.get("message_id"),
                int(args.get("limit", 50)),
                int(args.get("offset", 0)),
            )
        if name == "passport_get_runtime":
            return self.get_runtime()
        if name == "passport_read_file":
            max_bytes = args.get("max_bytes")
            return self.read_file(str(args.get("path", "")), int(max_bytes) if max_bytes is not None else None)
        if name == "agenttransfer_capture":
            return self.capture(args)
        raise PassportMcpError("unknown_tool", f"未知工具: {name}", {"tool": name})


def _tool_result(payload: dict, is_error: bool = False) -> dict:
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    return {
        "content": [{"type": "text", "text": text}],
        "structuredContent": payload,
        "isError": is_error,
    }


def _tool_error(code: str, message: str, details: dict | None = None) -> dict:
    return _tool_result(
        {"status": "error", "code": code, "message": message, "details": details or {}},
        is_error=True,
    )


class McpServer:
    def __init__(self, tools: PassportTools):
        self.tools = tools
        self.initialized = False

    def _initialize(self, params: dict) -> dict:
        requested = params.get("protocolVersion")
        protocol = requested if requested in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[-1]
        return {
            "protocolVersion": protocol,
            "capabilities": {
                "tools": {"listChanged": False},
                "prompts": {"listChanged": False},
            },
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
        }

    def handle(self, request: dict) -> dict | None:
        if not isinstance(request, dict):
            return self._error(None, -32600, "Invalid Request")
        method = request.get("method")
        request_id = request.get("id")
        params = request.get("params") or {}
        if request_id is None:
            # Notification: initialized/other. No response.
            return None
        if method == "initialize":
            self.initialized = True
            return self._result(request_id, self._initialize(params if isinstance(params, dict) else {}))
        if method == "ping":
            return self._result(request_id, {})
        if method == "tools/list":
            return self._result(request_id, {"tools": TOOL_DEFS})
        if method == "prompts/list":
            return self._result(request_id, {"prompts": PROMPT_DEFS})
        if method == "prompts/get":
            if not isinstance(params, dict):
                return self._error(request_id, -32602, "Invalid params")
            name = params.get("name")
            if name != RESUME_PROMPT_NAME:
                return self._error(request_id, -32602, f"Prompt not found: {name}")
            return self._result(
                request_id,
                {
                    "description": "Read the Passport progressively, then report status and next steps.",
                    "messages": [
                        {
                            "role": "user",
                            "content": {"type": "text", "text": RESUME_PROMPT_TEXT},
                        }
                    ],
                },
            )
        if method == "tools/call":
            if not isinstance(params, dict):
                return self._error(request_id, -32602, "Invalid params")
            name = params.get("name")
            arguments = params.get("arguments") or {}
            if not isinstance(name, str):
                return self._error(request_id, -32602, "tools/call requires name")
            try:
                payload = self.tools.call(name, arguments)
                return self._result(request_id, _tool_result(payload))
            except PassportMcpError as exc:
                return self._result(request_id, _tool_error(exc.code, str(exc), exc.details))
            except pc.PassportError as exc:
                return self._result(request_id, _tool_error("passport_error", str(exc)))
            except (TypeError, ValueError) as exc:
                return self._result(request_id, _tool_error("invalid_arguments", str(exc)))
            except Exception as exc:  # keep the server alive; do not leak content
                _log(f"tool failure: {type(exc).__name__}")
                return self._result(request_id, _tool_error("internal_error", "工具执行失败。"))
        return self._error(request_id, -32601, f"Method not found: {method}")

    @staticmethod
    def _result(request_id, result: dict) -> dict:
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    @staticmethod
    def _error(request_id, code: int, message: str, data: dict | None = None) -> dict:
        error = {"code": code, "message": message}
        if data:
            error["data"] = data
        return {"jsonrpc": "2.0", "id": request_id, "error": error}


def _missing_required(passport: Path) -> list[str]:
    return [rel for rel in pc.REQUIRED_FILES if not (Path(passport) / rel).is_file()]


def _resolve_passport(args: argparse.Namespace) -> dict:
    """Resolve --passport, then --passport-id; never guess a different path."""
    result = {
        "passport": None,
        "resolved_from": None,
        "argument": args.passport,
        "passport_id": args.passport_id,
        "missing_required": [],
        "errors": [],
    }
    if args.passport:
        candidate = Path(args.passport).expanduser()
        if not candidate.is_dir():
            result["errors"].append("argument_missing")
        else:
            missing = _missing_required(candidate)
            if missing:
                result["missing_required"] = missing
                result["errors"].append("argument_layout_incomplete")
                return result
            result["passport"] = candidate.resolve()
            result["resolved_from"] = "argument"
            return result
    if args.passport_id:
        registered = pc.lookup_passport_location(args.passport_id)
        if not registered:
            result["errors"].append("passport_id_not_registered")
        else:
            candidate = Path(registered)
            if not candidate.is_dir():
                result["errors"].append("registry_path_missing")
            else:
                missing = _missing_required(candidate)
                if missing:
                    result["missing_required"] = missing
                    result["errors"].append("registry_layout_incomplete")
                else:
                    result["passport"] = candidate.resolve()
                    result["resolved_from"] = "registry"
    return result


def _check_payload(args: argparse.Namespace) -> dict:
    resolved = _resolve_passport(args)
    ok = resolved["passport"] is not None
    payload = {
        "ok": ok,
        "server": SERVER_NAME,
        "server_version": SERVER_VERSION,
        "passport": str(resolved["passport"]) if ok else None,
        "resolved_from": resolved["resolved_from"],
        "argument": resolved["argument"],
        "passport_id": resolved["passport_id"],
        "missing_required": resolved["missing_required"],
        "errors": resolved["errors"],
    }
    if not ok:
        payload["error"] = "passport_unresolvable"
    return payload


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Read-only Agent Passport MCP server (stdio).")
    parser.add_argument(
        "--mcp",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--passport",
        default=os.environ.get("AGENTTRANSFER_PASSPORT"),
        help="Passport directory; defaults to AGENTTRANSFER_PASSPORT",
    )
    parser.add_argument(
        "--passport-id",
        default=None,
        help="passport_id used to resolve the last recorded path when --passport is missing",
    )
    parser.add_argument(
        "--max-bytes",
        type=int,
        default=DEFAULT_MAX_BYTES,
        help=f"maximum bytes returned by passport_read_file (default {DEFAULT_MAX_BYTES})",
    )
    parser.add_argument(
        "--capture-out",
        default=None,
        help="agenttransfer_capture 的输出目录；默认写入应用运行目录的 captures/",
    )
    parser.add_argument(
        "--repo",
        default=None,
        help="agenttransfer_capture 捕获 Git 现场的仓库目录；默认当前工作目录",
    )
    parser.add_argument("--debug", action="store_true", help="log request methods to stderr")
    parser.add_argument(
        "--check",
        action="store_true",
        help="validate the configured passport and print one JSON object, then exit",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
        sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    except AttributeError:
        pass
    args = _parse_args(argv)
    if args.check:
        payload = _check_payload(args)
        sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
        sys.stdout.flush()
        return 0 if payload["ok"] else 1
    resolved = _resolve_passport(args)
    if resolved["passport"] is None:
        detail = ",".join(resolved["errors"]) or "no_passport_argument"
        _log(f"no usable passport ({detail})")
        return 2
    passport = resolved["passport"]
    if resolved["resolved_from"] == "registry":
        _log(f"passport path fallback via registry: {passport}")
    tools = PassportTools(
        passport,
        args.max_bytes,
        capture_out=args.capture_out,
        capture_repo=args.repo,
    )
    server = McpServer(tools)
    _log(f"serving {passport.resolve()} (read + capture)")
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except json.JSONDecodeError:
            sys.stdout.write(json.dumps(McpServer._error(None, -32700, "Parse error")) + "\n")
            sys.stdout.flush()
            continue
        if args.debug and isinstance(request, dict):
            _log(f"request method={request.get('method')} id={request.get('id')}")
        response = server.handle(request)
        if response is not None:
            sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
