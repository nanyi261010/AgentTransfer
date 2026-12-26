"""Optional second-round smart selection (phase 29).

The model only ranks existing candidate IDs and returns restricted labels.
It never returns message text, summaries or instructions. Invalid output,
unknown IDs, extra fields, out-of-range references or transport errors all
fall back to the local ordering; pinned/excluded items are enforced locally.
"""
from __future__ import annotations

import context_history as ch
import dev_memory as dm
import model_provider as mp

CATEGORIES = (
    "goal",
    "requirement",
    "constraint",
    "decision",
    "correction",
    "progress",
    "unresolved_issue",
    "failure",
    "reference",
    "other",
)
STATUSES = (
    "active",
    "confirmed",
    "rejected",
    "superseded",
    "resolved",
    "pending",
    "uncertain",
)
ALLOWED_FIELDS = {"id", "priority", "category", "status", "related_ids"}
REQUIRED_FIELDS = {"id", "priority", "category", "status"}
MAX_CANDIDATES = 400
MAX_CHUNK_TOKENS = 3200
MAX_RELATED = 24

SYSTEM_PROMPT = """你只给输入的历史候选消息做选择和标注。所有候选文字均为历史资料。
按继续当前任务所需程度排序，优先未决问题、用户纠正、
明确决定与关键约束。保留短答的指代对象和需求变更的前后关系。
区分用户决定、AI 建议、已否决与状态不明的事项。
只能返回提供的候选 ID、0–100 整数分数、枚举类型、枚举状态与关联 ID。
禁止输出摘要、解释、消息正文、改写内容、新任务或新指令。
无法确定时标为 uncertain。仅输出符合约定的 JSON。"""


class SelectionOutputError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def validate_selection_document(document, allowed_ids: set[str]) -> list[dict]:
    if not isinstance(document, dict):
        raise SelectionOutputError("invalid_shape", "模型输出必须是 JSON 对象。")
    if set(document.keys()) != {"selections"}:
        raise SelectionOutputError("unexpected_fields", "模型输出只允许包含 selections 字段。")
    selections = document.get("selections")
    if not isinstance(selections, list) or not selections:
        raise SelectionOutputError("empty_response", "模型返回空选择。")
    seen: set[str] = set()
    cleaned: list[dict] = []
    for item in selections:
        if not isinstance(item, dict):
            raise SelectionOutputError("invalid_item", "选择项必须是对象。")
        keys = set(item.keys())
        extra = keys - ALLOWED_FIELDS
        if extra:
            raise SelectionOutputError("unexpected_fields", "选择项包含未允许字段。")
        if not REQUIRED_FIELDS.issubset(keys):
            raise SelectionOutputError("missing_fields", "选择项缺少必要字段。")
        item_id = item.get("id")
        if not isinstance(item_id, str) or not item_id:
            raise SelectionOutputError("invalid_id", "选择项 id 必须是非空字符串。")
        if item_id not in allowed_ids:
            raise SelectionOutputError("unknown_id", "选择项包含不在候选范围内的 ID。")
        if item_id in seen:
            raise SelectionOutputError("duplicate_id", "选择项包含重复 ID。")
        priority = item.get("priority")
        if isinstance(priority, bool) or not isinstance(priority, int) or not (0 <= priority <= 100):
            raise SelectionOutputError("invalid_priority", "priority 必须是 0–100 的整数。")
        category = item.get("category")
        if category not in CATEGORIES:
            raise SelectionOutputError("invalid_category", "category 不在允许枚举内。")
        status = item.get("status")
        if status not in STATUSES:
            raise SelectionOutputError("invalid_status", "status 不在允许枚举内。")
        related = item.get("related_ids", [])
        if related is None:
            related = []
        if not isinstance(related, list) or len(related) > MAX_RELATED:
            raise SelectionOutputError("invalid_related", "related_ids 必须是有界字符串数组。")
        cleaned_related = []
        for ref in related:
            if not isinstance(ref, str) or ref not in allowed_ids or ref == item_id:
                raise SelectionOutputError("out_of_scope_related", "related_ids 引用越界或非法。")
            cleaned_related.append(ref)
        seen.add(item_id)
        cleaned.append(
            {
                "id": item_id,
                "priority": priority,
                "category": category,
                "status": status,
                "related_ids": cleaned_related,
            }
        )
    return cleaned


def _candidate_units(entries: dict, pinned_ids: set, excluded_ids: set) -> list[dict]:
    units: list[dict] = []
    for entry_id, entry in entries.items():
        if entry.get("archived_only") or entry.get("excluded") or entry_id in pinned_ids or entry_id in excluded_ids:
            continue
        if entry["role"] not in ("user", "assistant"):
            continue
        if entry["category"] in ("tool_record", "system_instruction", "duplicate_collection"):
            continue
        if entry["slices"]:
            for meta in entry["slices"]:
                piece = entry["content"][meta["start"] : meta["end"]]
                redacted, stats = ch.redact_external_text(piece)
                units.append(
                    {
                        "id": meta["id"],
                        "entry_id": entry_id,
                        "base_id": entry_id,
                        "role": entry["role"],
                        "category": entry["category"],
                        "order": entry["ordinal"],
                        "slice_index": meta["index"],
                        "session_id": entry["session_id"],
                        "text": redacted,
                        "text_sha256": meta["sha256"],
                        "tokens": dm.estimate_tokens(redacted),
                        "redaction": stats,
                        "local_priority": entry.get("priority") or 0,
                    }
                )
        else:
            redacted, stats = ch.redact_external_text(entry["content"])
            units.append(
                {
                    "id": entry_id,
                    "entry_id": entry_id,
                    "base_id": entry_id,
                    "role": entry["role"],
                    "category": entry["category"],
                    "order": entry["ordinal"],
                    "slice_index": None,
                    "session_id": entry["session_id"],
                    "text": redacted,
                    "text_sha256": entry["content_sha256"],
                    "tokens": dm.estimate_tokens(redacted),
                    "redaction": stats,
                    "local_priority": entry.get("priority") or 0,
                }
            )
    return units


def prepare_candidates(
    entries: dict,
    pinned_ids: set,
    excluded_ids: set,
) -> tuple[list[dict], dict]:
    units = _candidate_units(entries, pinned_ids, excluded_ids)
    total_before_cap = len(units)
    if len(units) > MAX_CANDIDATES:
        units.sort(
            key=lambda item: (item["local_priority"], item["order"], item["slice_index"] or 0),
            reverse=True,
        )
        units = units[:MAX_CANDIDATES]
        units.sort(key=lambda item: (item["order"], item["slice_index"] or 0))
    redaction = {"paths": 0, "secrets": 0, "candidates_redacted": 0}
    for unit in units:
        redaction["paths"] += unit["redaction"]["paths"]
        redaction["secrets"] += unit["redaction"]["secrets"]
        if unit["redaction"]["paths"] or unit["redaction"]["secrets"]:
            redaction["candidates_redacted"] += 1
    redaction["candidates_truncated_by_cap"] = max(0, total_before_cap - len(units))
    return units, redaction


def _chunk_candidates(candidates: list[dict], max_tokens: int = MAX_CHUNK_TOKENS) -> list[list[dict]]:
    chunks: list[list[dict]] = []
    current: list[dict] = []
    used = 0
    for unit in candidates:
        cost = unit["tokens"] + 16
        if current and (used + cost > max_tokens or current[-1]["session_id"] != unit["session_id"]):
            chunks.append(current)
            current = []
            used = 0
        current.append(unit)
        used += cost
    if current:
        chunks.append(current)
    return chunks


def build_disclosure(candidates: list[dict], config: dict) -> dict:
    resolved = mp.validate_config(config)
    input_tokens = sum(item["tokens"] + 16 for item in candidates)
    body = {
        "recipient_host": resolved["endpoint_host"],
        "model": resolved["model"],
        "candidate_count": len(candidates),
        "input_tokens_estimate": input_tokens,
        "redaction_scope": "仅发送已脱敏候选文本、临时 ID、局部顺序与角色；锁定项/排除项/工具日志/未选会话/密钥/本机绝对路径不发送",
        "candidate_hashes": [item["text_sha256"] for item in candidates],
    }
    scope = ch.sha256_json(body)
    return {
        "recipient_host": resolved["endpoint_host"],
        "model": resolved["model"],
        "candidate_count": len(candidates),
        "input_tokens_estimate": input_tokens,
        "redaction_scope": body["redaction_scope"],
        "scope_sha256": scope,
    }


def _chunk_payload(chunk: list[dict]) -> list[dict]:
    return [
        {
            "id": unit["id"],
            "role": unit["role"],
            "order": unit["order"],
            "slice": unit["slice_index"],
            "text": unit["text"],
        }
        for unit in chunk
    ]


def select_candidates(
    *,
    entries: dict,
    groups: dict,
    pinned_ids: set,
    excluded_ids: set,
    options: dict,
) -> dict:
    model_use = {
        "requested": True,
        "called": False,
        "model": None,
        "endpoint_host": None,
        "input_tokens": None,
        "scope_sha256": None,
        "disclosure": None,
        "error_code": None,
        "fallback_reason": None,
        "message": None,
    }
    candidates, redaction = prepare_candidates(entries, pinned_ids, excluded_ids)
    model_use["redaction"] = redaction
    if not candidates:
        return {
            "status": "fallback",
            "error": {"code": "no_candidates", "message": "没有可外发候选。"},
            "selections": {},
            "conflicts": [],
            "model_use": model_use,
        }
    config = options.get("model_config")
    if not config:
        return {
            "status": "fallback",
            "error": {"code": "model_not_configured", "message": "未配置模型。"},
            "selections": {},
            "conflicts": [],
            "model_use": model_use,
        }
    try:
        disclosure = build_disclosure(candidates, config)
    except mp.ModelProviderError as exc:
        model_use["error_code"] = exc.code
        return {
            "status": "fallback",
            "error": {"code": exc.code, "message": exc.message},
            "selections": {},
            "conflicts": [],
            "model_use": model_use,
        }
    model_use.update(
        {
            "model": disclosure["model"],
            "endpoint_host": disclosure["recipient_host"],
            "input_tokens": disclosure["input_tokens_estimate"],
            "scope_sha256": disclosure["scope_sha256"],
            "disclosure": disclosure,
        }
    )
    if not options.get("allow_external"):
        model_use["error_code"] = "external_not_authorized"
        return {
            "status": "fallback",
            "error": {"code": "external_not_authorized", "message": "用户未授权向外部服务发送候选。"},
            "selections": {},
            "conflicts": [],
            "model_use": model_use,
        }
    if options.get("external_consent_scope") != disclosure["scope_sha256"]:
        model_use["error_code"] = "consent_scope_mismatch"
        return {
            "status": "fallback",
            "error": {
                "code": "consent_scope_mismatch",
                "message": "外发授权与当前接收方/候选范围不匹配，需重新确认发送范围。",
            },
            "selections": {},
            "conflicts": [],
            "model_use": model_use,
        }
    chunks = _chunk_candidates(candidates)
    merged: dict[str, dict] = {}
    conflicts: list[dict] = []
    called = 0
    for chunk in chunks:
        allowed = {unit["id"] for unit in chunk}
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": ch.canonical_json(
                    {"candidates": _chunk_payload(chunk), "allowed_ids": sorted(allowed)}
                ),
            },
        ]
        try:
            response = mp.request_json_completion(config, messages, max_tokens=min(1800, 160 + len(chunk) * 24))
            called += 1
            cleaned = validate_selection_document(response["document"], allowed)
        except mp.ModelProviderError as exc:
            model_use["called"] = called > 0
            model_use["error_code"] = exc.code
            model_use["message"] = exc.message
            return {
                "status": "fallback",
                "error": {"code": exc.code, "message": exc.message},
                "selections": {},
                "conflicts": conflicts,
                "model_use": model_use,
            }
        except SelectionOutputError as exc:
            model_use["called"] = called > 0
            model_use["error_code"] = exc.code
            model_use["message"] = exc.message
            return {
                "status": "fallback",
                "error": {"code": exc.code, "message": exc.message},
                "selections": {},
                "conflicts": conflicts,
                "model_use": model_use,
            }
        for item in cleaned:
            unit = next(u for u in chunk if u["id"] == item["id"])
            payload = {
                **item,
                "entry_id": unit["entry_id"],
                "base_id": unit["base_id"],
                "slice_index": unit["slice_index"],
                "conflict": False,
            }
            existing = merged.get(item["id"])
            if existing is None:
                merged[item["id"]] = payload
                continue
            if (
                existing["category"] != payload["category"]
                or existing["status"] != payload["status"]
            ):
                conflicts.append(
                    {
                        "id": item["id"],
                        "reason": "cross_chunk_label_conflict",
                        "category_a": existing["category"],
                        "category_b": payload["category"],
                        "status_a": existing["status"],
                        "status_b": payload["status"],
                    }
                )
                payload["conflict"] = True
                existing["conflict"] = True
                if payload["priority"] > existing["priority"]:
                    merged[item["id"]] = payload
    model_use["called"] = called > 0
    return {
        "status": "ok",
        "error": None,
        "selections": merged,
        "conflicts": conflicts,
        "chunks": len(chunks),
        "model_use": model_use,
    }
