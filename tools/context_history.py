"""Authorized history snapshot, local material segments and bounded retrieval.

History is only authoritative for the verified package being handed off. This
module builds stable local coordinates (`source:session:turn`), fixed Unicode
code-point slices and searchable local material segments. It never reaches
back to the sender machine or re-collects excluded content.
"""
from __future__ import annotations

import json
import math
import re
from pathlib import Path

import passport_common as pc
import dev_memory as dm

SLICE_CHARS = 1500
DEFAULT_HIT_LIMIT = 5
DEFAULT_HIT_CHARS = 300
DEFAULT_CONTEXT_ROUNDS = 2
DEFAULT_QUERY_BUDGET = 2000
HISTORY_SCHEMA = "agenttransfer.history_index.v1"
SEGMENT_MAX_CHARS = 24_000

_WIN_ABS_RE = re.compile(r"[A-Za-z]:[\\/][^\s\"'<>|]*")
_POSIX_ABS_RE = re.compile(r"(?<![\w./])/(?:home|Users|root|tmp|var|opt|mnt|srv)/[^\s\"'<>|]*")
_SECRET_RE = re.compile(
    r"(?:sk|pk|api|key|token)[-_][A-Za-z0-9_\-]{8,}|Bearer\s+[A-Za-z0-9._\-]{8,}",
    re.IGNORECASE,
)


def sha256_text(text: str) -> str:
    return pc.sha256_bytes((text or "").encode("utf-8"))


def canonical_json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_json(value) -> str:
    return sha256_text(canonical_json(value))


def safe_key(value: str, fallback: str = "unknown") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._\-\u4e00-\u9fff]+", "_", str(value or "")).strip("._")
    return cleaned[:80] or fallback


def load_snapshot(passport: Path) -> dict:
    passport = Path(passport).resolve()

    def optional_json(relative: str):
        path = passport / relative
        if not path.is_file():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            return None

    turns_path = passport / pc.TURNS_PATH
    turns = []
    if turns_path.is_file():
        for line in turns_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict):
                turns.append(item)
    system_prompt = None
    prompt_path = passport / "memory" / "system_prompt.md"
    if prompt_path.is_file():
        try:
            system_prompt = prompt_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            system_prompt = None
    return {
        "passport": str(passport),
        "manifest": optional_json("manifest.json") or {},
        "agent": optional_json("agent.json") or {},
        "turns": turns,
        "task": optional_json("memory/task.json"),
        "decisions": optional_json("memory/decisions.json"),
        "evidence": optional_json("memory/evidence.json"),
        "system_prompt": system_prompt,
    }


_VOLATILE_KEYS = {
    "captured_at",
    "created_at",
    "updated_at",
    "generated_at",
    "built_at",
    "rendered_at",
    "timestamp",
}


def _stable_value(value):
    if isinstance(value, dict):
        return {
            key: _stable_value(item)
            for key, item in value.items()
            if key not in _VOLATILE_KEYS
        }
    if isinstance(value, list):
        return [_stable_value(item) for item in value]
    return value


def snapshot_fingerprint(snapshot: dict) -> str:
    manifest = snapshot.get("manifest") or {}
    turn_hashes = []
    for turn in snapshot.get("turns") or []:
        if not isinstance(turn, dict):
            continue
        content = turn.get("content")
        if not isinstance(content, str):
            content = ""
        turn_hashes.append(
            [
                str(turn.get("source_id") or ""),
                str(turn.get("session_id") or ""),
                str(turn.get("turn_id") or ""),
                int(turn.get("ordinal") or 0),
                str(turn.get("role") or ""),
                str(turn.get("created_at") or ""),
                sha256_text(content),
                sha256_json(turn.get("tool_calls") or []),
            ]
        )
    doc = {
        "passport_id": manifest.get("passport_id"),
        "source_kind": (manifest.get("source") or {}).get("kind"),
        "turns": turn_hashes,
        "task": sha256_json(_stable_value(snapshot.get("task"))),
        "decisions": sha256_json(_stable_value(snapshot.get("decisions"))),
        "evidence": sha256_json(_stable_value(snapshot.get("evidence"))),
        "system_prompt_sha256": sha256_text(snapshot.get("system_prompt") or "")
        if snapshot.get("system_prompt") is not None
        else None,
    }
    return sha256_json(doc)


def _tool_calls_text(turn: dict) -> str:
    lines = []
    for call in turn.get("tool_calls") or []:
        if not isinstance(call, dict):
            continue
        name = call.get("name") or "tool"
        call_id = call.get("call_id") or "unknown"
        args = call.get("arguments")
        if isinstance(args, dict):
            args_text = json.dumps(args, ensure_ascii=False, sort_keys=True)
        else:
            args_text = str(args or "")
        excerpt = call.get("result_excerpt")
        ref = call.get("result_ref")
        lines.append(f"- tool_call {call_id} name={name} arguments={args_text[:1200]}")
        if isinstance(excerpt, str) and excerpt:
            lines.append(f"  result_excerpt: {excerpt[:1200]}")
        if isinstance(ref, str) and ref:
            lines.append(f"  result_ref: {ref}")
    return "\n".join(lines)


def build_records(snapshot: dict) -> list[dict]:
    manifest = snapshot.get("manifest") or {}
    source_kind = str((manifest.get("source") or {}).get("kind") or "unknown")
    records: list[dict] = []
    seen_ids: dict[str, int] = {}
    for position, turn in enumerate(snapshot.get("turns") or []):
        if not isinstance(turn, dict):
            continue
        role = str(turn.get("role") or "unknown")
        source_id = str(turn.get("source_id") or source_kind)
        session_id = str(turn.get("session_id") or "session-default")
        ordinal = int(turn.get("ordinal") or (position + 1))
        turn_id = str(turn.get("turn_id") or f"T-{ordinal:04d}")
        local_id = f"{source_id}:{session_id}:{turn_id}"
        if local_id in seen_ids:
            seen_ids[local_id] += 1
            local_id = f"{local_id}~{seen_ids[local_id]}"
        else:
            seen_ids[local_id] = 0
        content = turn.get("content")
        if not isinstance(content, str):
            content = "" if content is None else str(content)
        tool_calls = turn.get("tool_calls") if isinstance(turn.get("tool_calls"), list) else []
        native_ref = turn.get("native_ref") if isinstance(turn.get("native_ref"), dict) else {}
        native_value = str(native_ref.get("value") or "")
        archive_text = content
        if tool_calls:
            calls_text = _tool_calls_text(turn)
            archive_text = (content + "\n" + calls_text).strip() if content.strip() else calls_text
        slices = []
        if len(content) > SLICE_CHARS:
            for index, start in enumerate(range(0, len(content), SLICE_CHARS)):
                end = min(len(content), start + SLICE_CHARS)
                piece = content[start:end]
                slices.append(
                    {
                        "id": f"{local_id}#s{index}",
                        "index": index,
                        "start": start,
                        "end": end,
                        "chars": end - start,
                        "sha256": sha256_text(piece),
                        "token_est": dm.estimate_tokens(piece),
                    }
                )
        records.append(
            {
                "id": local_id,
                "turn_id": turn_id,
                "ordinal": ordinal,
                "position": position,
                "source_id": source_id,
                "session_id": session_id,
                "role": role,
                "created_at": str(turn.get("created_at") or ""),
                "content": content,
                "content_sha256": sha256_text(content),
                "chars": len(content),
                "token_est": dm.estimate_tokens(content),
                "tool_calls": tool_calls,
                "has_tool_calls": bool(tool_calls),
                "native_ref": native_ref,
                "native_value": native_value,
                "attribution": turn.get("attribution"),
                "fidelity": turn.get("fidelity"),
                "source_status": turn.get("source_status"),
                "archive_text": archive_text,
                "archive_sha256": sha256_text(archive_text),
                "slices": slices,
            }
        )
    return records


def match_record_id(records: list[dict], key: str) -> list[str]:
    """Resolve a message/slice id, turn_id, or native ref to record ids."""
    key = str(key or "").strip()
    if not key:
        return []
    slice_hit = None
    base = key
    if "#s" in key:
        base, _, suffix = key.rpartition("#s")
        if suffix.isdigit():
            slice_hit = int(suffix)
    matched = []
    for record in records:
        candidates = {record["id"], record["turn_id"], record.get("native_value") or ""}
        if key in candidates or base in candidates:
            matched.append(record["id"])
            continue
        if record["id"].endswith(":" + key) and base in (record["id"], record["turn_id"]):
            matched.append(record["id"])
    if slice_hit is not None:
        result = []
        for record_id in matched:
            record = next((item for item in records if item["id"] == record_id), None)
            if record and any(s["index"] == slice_hit for s in record["slices"]):
                result.append(f"{record_id}#s{slice_hit}")
        return result
    return matched


def filter_records(
    records: list[dict],
    *,
    query: str | None = None,
    session_id: str | None = None,
    role: str | None = None,
    start_time: str | None = None,
    end_time: str | None = None,
    filename: str | None = None,
    include_tool: bool = True,
) -> list[dict]:
    lowered = (query or "").strip().lower()
    name = (filename or "").strip().lower()
    output = []
    for record in records:
        if session_id and record["session_id"] != session_id:
            continue
        if role and role != "all" and record["role"] != role:
            continue
        if start_time and (record["created_at"] or "") < start_time:
            continue
        if end_time and (record["created_at"] or "") > end_time:
            continue
        if not include_tool and record["role"] == "tool":
            continue
        haystacks = []
        if record["role"] == "tool" or record["has_tool_calls"]:
            haystacks.append(record.get("archive_text") or "")
        else:
            haystacks.append(record.get("content") or "")
        if filename and name not in " \n".join(haystacks).lower():
            continue
        if lowered and not any(lowered in text.lower() for text in haystacks):
            continue
        output.append(record)
    return output


def _excerpt_with_range(text: str, query: str, max_chars: int) -> dict:
    if not text:
        return {"excerpt": "", "start": 0, "end": 0, "truncated": False}
    lowered = text.lower()
    index = lowered.find(query.lower()) if query else -1
    if index < 0:
        start = 0
    else:
        start = max(0, index - max(0, (max_chars - len(query)) // 2))
    end = min(len(text), start + max_chars)
    if end - start < max_chars:
        start = max(0, end - max_chars)
    value = text[start:end]
    return {
        "excerpt": value,
        "start": start,
        "end": end,
        "truncated": start > 0 or end < len(text),
    }


def _error_text(records: list[dict], record: dict) -> str:
    if record["role"] == "tool" or record["has_tool_calls"]:
        return record.get("archive_text") or ""
    return ""


def search_records(
    records: list[dict],
    query: str,
    *,
    limit: int = DEFAULT_HIT_LIMIT,
    offset: int = 0,
    session_id: str | None = None,
    role: str | None = None,
    start_time: str | None = None,
    end_time: str | None = None,
    filename: str | None = None,
    max_chars: int = DEFAULT_HIT_CHARS,
    context_rounds: int = 0,
    max_tokens: int = DEFAULT_QUERY_BUDGET,
) -> dict:
    if not isinstance(query, str):
        raise ValueError("query 必须是字符串。")
    query = query.strip()
    if not query and not any((session_id, role and role != "all", start_time, end_time, filename)):
        raise ValueError("query 与过滤条件不能同时为空。")
    limit = max(1, min(int(limit), 100))
    offset = max(0, int(offset))
    max_chars = max(40, min(int(max_chars), 4000))
    max_tokens = max(120, min(int(max_tokens), DEFAULT_QUERY_BUDGET))
    matched = filter_records(
        records,
        query=query,
        session_id=session_id,
        role=role,
        start_time=start_time,
        end_time=end_time,
        filename=filename,
    )
    matches = []
    for record in matched:
        text = record["content"] if record["role"] != "tool" else _error_text(records, record)
        if record["has_tool_calls"] and record["role"] != "tool":
            text = record["content"]
        searchable = text if text else (_error_text(records, record))
        if query.lower() not in searchable.lower() and query.lower() not in (record.get("archive_text") or "").lower():
            searchable = record.get("archive_text") or searchable
        excerpt = _excerpt_with_range(searchable, query, max_chars)
        hit = {
            "id": record["id"],
            "turn_id": record["turn_id"],
            "ordinal": record["ordinal"],
            "source_id": record["source_id"],
            "session_id": record["session_id"],
            "role": record["role"],
            "created_at": record["created_at"],
            "native_ref": record["native_ref"],
            "field": "archive" if (record["role"] == "tool" or record["has_tool_calls"]) else "content",
            "excerpt": excerpt["excerpt"],
            "content_range": [excerpt["start"], excerpt["end"]],
            "truncated": excerpt["truncated"],
            "content_sha256": record["content_sha256"],
            "context": [],
        }
        if context_rounds:
            same_session = [item for item in records if item["session_id"] == record["session_id"]]
            index = next(i for i, item in enumerate(same_session) if item["id"] == record["id"])
            for neighbor in same_session[max(0, index - context_rounds) : index]:
                hit["context"].append(
                    {
                        "id": neighbor["id"],
                        "turn_id": neighbor["turn_id"],
                        "role": neighbor["role"],
                        "excerpt": _excerpt_with_range(neighbor["content"], neighbor["content"][:1], 160)["excerpt"],
                        "relation": "before",
                    }
                )
            for neighbor in same_session[index + 1 : index + 1 + context_rounds]:
                hit["context"].append(
                    {
                        "id": neighbor["id"],
                        "turn_id": neighbor["turn_id"],
                        "role": neighbor["role"],
                        "excerpt": _excerpt_with_range(neighbor["content"], neighbor["content"][:1], 160)["excerpt"],
                        "relation": "after",
                    }
                )
        matches.append(hit)
    # Trim matches to the bounded response token budget; keep old fields first.
    response = {
        "status": "available",
        "query": query,
        "total": len(matches),
        "offset": offset,
        "limit": limit,
        "max_tokens": max_tokens,
        "response_tokens": 0,
        "truncated": False,
        "next_offset": None,
        "matches": [],
    }
    page = matches[offset : offset + limit]
    kept = []
    for hit in page:
        trial = dict(response, matches=kept + [hit])
        tokens = dm.estimate_tokens(canonical_json(trial))
        if kept and tokens > max_tokens:
            response["truncated"] = True
            break
        if not kept and tokens > max_tokens:
            # Always return one bounded hit: trim its excerpt further.
            kept.append(hit)
            break
        kept.append(hit)
    response["matches"] = kept
    response["next_offset"] = offset + len(kept) if (len(kept) < len(page) or offset + len(kept) < len(matches)) else None
    response["response_tokens"] = dm.estimate_tokens(canonical_json(response))
    return response


def turn_context(
    records: list[dict],
    *,
    turn_id: str | None = None,
    message_id: str | None = None,
    before: int = 2,
    after: int = 2,
    max_chars: int = 1500,
    max_tokens: int = DEFAULT_QUERY_BUDGET,
) -> dict:
    key = str(turn_id or message_id or "").strip()
    if not key:
        raise ValueError("需要提供 turn_id 或 message_id。")
    ids = match_record_id(records, key)
    if not ids:
        raise KeyError(key)
    base_id = ids[0].split("#s")[0]
    target = next(item for item in records if item["id"] == base_id)
    same_session = [item for item in records if item["session_id"] == target["session_id"]]
    index = next(i for i, item in enumerate(same_session) if item["id"] == target["id"])
    window = same_session[max(0, index - max(0, before)) : index + 1 + max(0, after)]
    result = {
        "status": "available",
        "session_id": target["session_id"],
        "anchor_id": target["id"],
        "turns": [],
        "truncated": False,
        "max_tokens": max_tokens,
    }
    for record in window:
        text = record["content"] if record["content"] else record.get("archive_text") or ""
        clipped = _excerpt_with_range(text, "", max_chars)
        item = {
            "id": record["id"],
            "turn_id": record["turn_id"],
            "ordinal": record["ordinal"],
            "role": record["role"],
            "created_at": record["created_at"],
            "content": clipped["excerpt"],
            "content_range": [clipped["start"], clipped["end"]],
            "content_truncated": clipped["truncated"],
            "content_sha256": record["content_sha256"],
            "is_anchor": record["id"] == target["id"],
        }
        trial = dict(result, turns=result["turns"] + [item])
        if result["turns"] and dm.estimate_tokens(canonical_json(trial)) > max_tokens:
            result["truncated"] = True
            break
        result["turns"].append(item)
    result["response_tokens"] = dm.estimate_tokens(canonical_json(result))
    return result


def read_turn_page(
    records: list[dict],
    turn_id: str,
    *,
    offset: int = 0,
    max_chars: int = 20_000,
    max_tokens: int = DEFAULT_QUERY_BUDGET,
) -> dict:
    ids = match_record_id(records, turn_id)
    if not ids:
        raise KeyError(turn_id)
    record = next(item for item in records if item["id"] == ids[0].split("#s")[0])
    content = record["content"]
    offset = max(0, min(int(offset), len(content)))
    limit = max(200, min(int(max_chars), 20_000))
    # Shrink until the JSON response fits the requested budget.
    while True:
        piece = content[offset : offset + limit]
        response = {
            "status": "available",
            "id": record["id"],
            "turn_id": record["turn_id"],
            "ordinal": record["ordinal"],
            "role": record["role"],
            "created_at": record["created_at"],
            "content": piece,
            "content_offset": offset,
            "content_range": [offset, offset + len(piece)],
            "content_chars": len(content),
            "content_sha256": record["content_sha256"],
            "slice_sha256": sha256_text(piece),
            "content_truncated": offset + len(piece) < len(content),
            "next_offset": offset + len(piece) if offset + len(piece) < len(content) else None,
            "max_tokens": max_tokens,
            "response_tokens": 0,
        }
        tokens = dm.estimate_tokens(canonical_json(response))
        if tokens <= max_tokens or limit <= 200:
            response["response_tokens"] = tokens
            return response
        limit = max(200, int(limit * max_tokens / max(1, tokens) * 0.9))


def write_history_materials(
    materials_dir: Path,
    snapshot: dict,
    records: list[dict],
    selected_ids: list[str],
    plan_id: str,
) -> dict:
    """Write a compact index and readable relative-path segments."""
    materials_dir = Path(materials_dir)
    history_dir = materials_dir / "history"
    history_dir.mkdir(parents=True, exist_ok=True)
    selected_bases = {str(item).split("#s")[0] for item in selected_ids}
    pages = []
    page_index = 0
    current_lines: list[str] = []
    current_chars = 0
    current_meta = {}

    def flush():
        nonlocal page_index, current_lines, current_chars, current_meta
        if not current_lines:
            return
        page_index += 1
        rel = f"history/segments/part-{page_index:03d}.md"
        target = materials_dir / rel
        pc.ensure_parent(target)
        pc.write_text_atomic(target, "\n".join(current_lines).rstrip() + "\n")
        pages.append(
            {
                "page": page_index,
                "path": rel,
                "session_id": current_meta.get("session_id"),
                "first_ordinal": current_meta.get("first_ordinal"),
                "last_ordinal": current_meta.get("last_ordinal"),
                "first_id": current_meta.get("first_id"),
                "last_id": current_meta.get("last_id"),
                "checksum": pc.tagged_sha256(target),
            }
        )
        current_lines = []
        current_chars = 0
        current_meta = {}

    entries = []
    for record in records:
        marker = "selected" if record["id"] in selected_bases else "archived"
        header = (
            f"## [{record['id']}] role={record['role']} ordinal={record['ordinal']} "
            f"time={record['created_at'] or 'unknown'} sha256={record['content_sha256'][:16]} "
            f"chars={record['chars']} status={marker}"
        )
        body = record.get("archive_text") or record.get("content") or ""
        if record["slices"]:
            body = record.get("archive_text") or record.get("content") or ""
        block = header + "\n\n" + body + "\n"
        if current_lines and current_chars + len(block) > SEGMENT_MAX_CHARS:
            flush()
        if not current_meta:
            current_meta = {
                "session_id": record["session_id"],
                "first_ordinal": record["ordinal"],
                "first_id": record["id"],
            }
        current_lines.append(block)
        current_chars += len(block)
        current_meta["last_ordinal"] = record["ordinal"]
        current_meta["last_id"] = record["id"]
        entries.append(
            {
                "id": record["id"],
                "turn_id": record["turn_id"],
                "source_id": record["source_id"],
                "session_id": record["session_id"],
                "ordinal": record["ordinal"],
                "role": record["role"],
                "created_at": record["created_at"],
                "chars": record["chars"],
                "content_sha256": record["content_sha256"],
                "archive_sha256": record["archive_sha256"],
                "source_status": record.get("source_status") or "authorized",
                "selected_before": record["id"] in selected_bases,
                "archived_only": record["role"] == "system"
                or record["role"] == "tool"
                or record["has_tool_calls"],
                "slices": [
                    {
                        "id": item["id"],
                        "index": item["index"],
                        "start": item["start"],
                        "end": item["end"],
                        "chars": item["chars"],
                        "sha256": item["sha256"],
                    }
                    for item in record["slices"]
                ],
                "page": None,
                "path": None,
            }
        )
    flush()
    # Assign page ownership in record order (cheap and exact).
    cursor = 0
    for page in pages:
        while cursor < len(entries):
            entry = entries[cursor]
            if entry["id"] == page["first_id"]:
                break
            cursor += 1
        start = cursor
        while cursor < len(entries):
            entries[cursor]["page"] = page["page"]
            entries[cursor]["path"] = page["path"]
            if entries[cursor]["id"] == page["last_id"]:
                cursor += 1
                break
            cursor += 1
        page["entry_count"] = cursor - start
    index_doc = {
        "schema_version": HISTORY_SCHEMA,
        "plan_id": plan_id,
        "built_at": pc.now_iso(),
        "source_fingerprint": snapshot_fingerprint(snapshot),
        "passport_id": (snapshot.get("manifest") or {}).get("passport_id"),
        "source_kind": ((snapshot.get("manifest") or {}).get("source") or {}).get("kind"),
        "record_count": len(entries),
        "selected_count": sum(1 for item in entries if item["selected_before"]),
        "archived_only_count": sum(1 for item in entries if item["archived_only"]),
        "pages": pages,
        "entries": entries,
        "limits": {
            "authorized_scope": "本包已授权且已脱敏的会话记录",
            "sender_paths_required": False,
            "note": "索引只覆盖本次交接包；缺失项不代表历史不存在。",
        },
    }
    index_path = history_dir / "index.json"
    pc.write_json_atomic(index_path, index_doc)
    readme = "\n".join(
        [
            "# 本机历史原文索引",
            "",
            f"- 计划 ID：`{plan_id}`",
            f"- 索引文件：`history/index.json`（schema `{HISTORY_SCHEMA}`）",
            f"- 原文分段目录：`history/segments/`（共 {len(pages)} 页，相对路径，可直接打开）",
            f"- 记录数：{len(entries)}；本次启动已选 {index_doc['selected_count']}；仅归档 {index_doc['archived_only_count']}",
            "- 索引与分段只含本次已授权、已脱敏的交接包内容；不依赖发送方路径。",
            "- 检索方式：在 `history/segments/` 中按关键词/文件名/用户原话搜索；每条标题含消息 ID、轮次、时间与哈希。",
            "- 长消息按固定 Unicode 码点切片，片段 ID 为 `<消息ID>#s<序号>`，范围与哈希见 `history/index.json`。",
            "- 找不到时请区分：来源未采集、当前入口不可访问、查询无匹配。",
            "",
        ]
    )
    pc.write_text_atomic(history_dir / "README.md", readme)
    return {
        "history_dir": str(history_dir),
        "index_path": str(index_path),
        "index_rel": "history/index.json",
        "readme_rel": "history/README.md",
        "segments_dir_rel": "history/segments/",
        "page_count": len(pages),
        "record_count": len(entries),
        "selected_count": index_doc["selected_count"],
        "index_sha256": sha256_text(canonical_json(index_doc)),
    }


def load_history_index(history_dir: Path) -> dict | None:
    path = Path(history_dir) / "index.json"
    if not path.is_file():
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict) or doc.get("schema_version") != HISTORY_SCHEMA:
        return None
    return doc


def redact_external_text(text: str) -> tuple[str, dict]:
    """Redact local absolute paths and secret-like tokens before external send."""
    counts = {"paths": 0, "secrets": 0}
    value = text or ""
    value, secret_count = _SECRET_RE.subn("<secret>", value)
    counts["secrets"] = secret_count
    value, win_count = _WIN_ABS_RE.subn("<local_path>", value)
    value, posix_count = _POSIX_ABS_RE.subn("<local_path>", value)
    counts["paths"] = win_count + posix_count
    return value, counts
