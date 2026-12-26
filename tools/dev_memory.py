"""Development memory and evidence management (Phase 23).

Builds user-reviewable development memory on top of the unified SQLite data
layer:
- rule-based draft extraction over Codex / Claude / TRAE messages (via
  ``draft_extract.extract_unified_drafts``)
- requirement versions (draft / active / superseded / rejected / conflicted /
  unresolved) with change, rejection and unresolved issue handling
- decision timeline with proposed / active / rejected / superseded versions
- conflict detection and user resolution
- evidence records pointing back to ``session_id`` + ``message_id`` + quote
- user confirmation / edit / rejection with audit revisions
- compact / standard / archive context bundles with local token estimation

All automatic extraction stays a draft until user review or is a direct quote
from a user message with explicit evidence. Sensitive canonical rule files are
never touched by this module.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import draft_extract as dx  # noqa: E402
import unified_data as ud  # noqa: E402
import unified_store as us  # noqa: E402

MEMORY_SCHEMA_VERSION = "agenttransfer.memory.v1"
MEMORY_REPORT_SCHEMA = "agenttransfer.memory_extraction.v1"
CONTEXT_SCHEMA_VERSION = "agenttransfer.context.v1"
TZ = timezone(timedelta(hours=8))

STATUSES = ("draft", "active", "superseded", "rejected", "conflicted", "unresolved")
STATUS_LABELS = {
    "draft": "待确认",
    "active": "当前有效",
    "superseded": "已被替代",
    "rejected": "已明确拒绝",
    "conflicted": "存在冲突",
    "unresolved": "尚未决定",
}
KINDS = ("requirement", "constraint", "issue")
KIND_LABELS = {"requirement": "需求", "constraint": "约束", "issue": "未决问题"}
CONTEXT_MODES = {
    "compact": "精简模式",
    "standard": "标准模式",
    "archive": "完整归档",
}
CONTEXT_MODE_DESCRIPTIONS = {
    "compact": "仅包含当前任务、关键需求、约束与下一步，适合快速接手。",
    "standard": "包含项目摘要、开发记忆、重要证据与近期对话，适合日常迁移。",
    "archive": "包含选定范围内全部可获取原文与完整记忆材料，不截断，适合审计归档。",
}
TOKEN_ESTIMATE_METHOD = "local_char_estimate_v1"
TOKEN_ESTIMATE_DESCRIPTION = (
    "本地字符估算：CJK 字符（中文/日文/韩文）按 1 token/字符，"
    "其余非空白字符按约 4 字符/token 向上取整；不是模型精确 tokenizer，"
    "实际 token 数会因模型与分词方式不同而略有差异。"
)
DEFAULT_RECENT_MESSAGES = 20

REQ_COLUMNS = (
    "id", "project_id", "content", "status", "confirmed_by", "evidence_json",
    "created_at", "updated_at", "kind", "topic_key", "source", "session_id",
    "message_id", "turn_index", "rationale", "confidence", "supersedes",
    "superseded_by", "rejected_by", "origin", "metadata_json",
)
DEC_COLUMNS = (
    "id", "project_id", "title", "statement", "status", "confirmed_by",
    "evidence_json", "created_at", "updated_at", "topic_key", "source",
    "session_id", "message_id", "turn_index", "rationale", "confidence",
    "decided_at", "supersedes", "superseded_by", "rejected_by", "origin",
    "metadata_json",
)
TASK_COLUMNS = (
    "id", "project_id", "title", "status", "detail_json", "created_at",
    "updated_at", "source", "session_id", "message_id", "evidence_json",
    "confidence", "task_kind", "origin",
)
EVIDENCE_COLUMNS = (
    "id", "project_id", "session_id", "message_id", "source", "quote",
    "created_at", "seq", "role", "quote_hash", "owner_type", "owner_id",
    "metadata_json",
)
CONFLICT_COLUMNS = (
    "id", "project_id", "kind", "topic_key", "summary", "status", "severity",
    "requirement_ids_json", "decision_ids_json", "evidence_json", "resolution",
    "origin", "created_at", "updated_at",
)


class MemoryError(RuntimeError):
    """Domain error for development memory operations."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _now() -> str:
    return us.now_iso()


def _clean(value) -> str:
    return dx._clean(value)


def _dedupe(value: str) -> str:
    return dx._dedupe_key(value or "")


def _id(prefix: str, *parts) -> str:
    raw = "|".join(str(part if part is not None else "") for part in parts)
    return f"{prefix}_{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:14]}"


def _sha256(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def _loads(value, default):
    if value in (None, ""):
        return default
    if isinstance(value, (dict, list)):
        return value
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError, json.JSONDecodeError):
        return default
    return parsed if isinstance(parsed, type(default)) else default


def _dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def _parse_ts(value) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=TZ)
    return parsed.timestamp()


def _project_key(project_id) -> str:
    return str(project_id or "")


def _project_clause(project_id, column: str = "project_id"):
    if project_id is None:
        return f"{column} IS NULL", ()
    return f"{column}=?", (project_id,)


def _truncate(text: str, limit: int = 300) -> str:
    return dx._truncate(text or "", limit)


# ---------------------------------------------------------------------------
# Evidence helpers
# ---------------------------------------------------------------------------


def _normalize_evidence(ev: dict | None, *, quote_fallback: str = "") -> dict:
    ev = ev if isinstance(ev, dict) else {}
    quote = _clean(ev.get("quote") or quote_fallback)
    timestamp = ev.get("timestamp")
    seq = ev.get("seq")
    if not isinstance(seq, int):
        seq = None
    return {
        "source": str(ev.get("source") or ""),
        "session_id": str(ev.get("session_id") or ""),
        "source_session_id": str(ev.get("source_session_id") or ""),
        "project_id": str(ev.get("project_id") or ""),
        "message_id": str(ev.get("message_id") or ""),
        "seq": seq,
        "role": str(ev.get("role") or ""),
        "quote": _truncate(quote, dx.MAX_EVIDENCE_QUOTE),
        "timestamp": timestamp if isinstance(timestamp, str) else None,
        "content_hash": str(ev.get("content_hash") or ""),
    }


def _ev_from_signal(sig: dict) -> dict:
    evidence = sig.get("evidence")
    if isinstance(evidence, list) and evidence:
        return _normalize_evidence(evidence[0], quote_fallback=sig.get("quote") or sig.get("text") or "")
    return _normalize_evidence(
        {
            "source": sig.get("source"),
            "session_id": sig.get("session_id"),
            "source_session_id": sig.get("source_session_id"),
            "project_id": sig.get("project_id"),
            "message_id": sig.get("message_id"),
            "seq": sig.get("seq"),
            "role": sig.get("role"),
            "quote": sig.get("quote") or sig.get("text"),
            "timestamp": sig.get("timestamp"),
        }
    )


def _append_evidence(item: dict, ev: dict) -> bool:
    evidence = item.setdefault("evidence", [])
    key = (ev.get("session_id"), ev.get("message_id"), _dedupe(ev.get("quote") or ""))
    for existing in evidence:
        existing_key = (
            existing.get("session_id"),
            existing.get("message_id"),
            _dedupe(existing.get("quote") or ""),
        )
        if existing_key == key:
            return False
    evidence.append(ev)
    return True


def _evidence_row(owner_type: str, owner_id: str, project_id, ev: dict, now: str) -> dict:
    ev = _normalize_evidence(ev)
    ev_id = _id(
        "ev",
        owner_type,
        owner_id,
        ev.get("source"),
        ev.get("session_id"),
        ev.get("message_id"),
        ev.get("quote"),
    )
    return {
        "id": ev_id,
        "project_id": project_id,
        "session_id": ev.get("session_id"),
        "message_id": ev.get("message_id"),
        "source": ev.get("source"),
        "quote": ev.get("quote"),
        "created_at": now,
        "seq": ev.get("seq"),
        "role": ev.get("role"),
        "quote_hash": _sha256(ev.get("quote") or ""),
        "owner_type": owner_type,
        "owner_id": owner_id,
        "metadata_json": _dumps(
            {
                "source_session_id": ev.get("source_session_id") or "",
                "timestamp": ev.get("timestamp"),
                "content_hash": ev.get("content_hash") or "",
                "project_id": ev.get("project_id") or "",
            }
        ),
    }


def _insert_evidence_rows(con, owner_type: str, owner_id: str, project_id, evidence: list, now: str) -> int:
    count = 0
    seen: set[str] = set()
    for ev in evidence or []:
        row = _evidence_row(owner_type, owner_id, project_id, ev, now)
        if row["id"] in seen:
            continue
        seen.add(row["id"])
        con.execute(
            f"INSERT OR REPLACE INTO evidence ({','.join(EVIDENCE_COLUMNS)}) "
            f"VALUES ({','.join('?' for _ in EVIDENCE_COLUMNS)})",
            tuple(row.get(col) for col in EVIDENCE_COLUMNS),
        )
        count += 1
    return count


# ---------------------------------------------------------------------------
# Loading sessions and messages
# ---------------------------------------------------------------------------


def _session_payload(con, session_row, message_limit=None) -> dict:
    session = dict(session_row)
    base_sql = (
        "SELECT id, source, session_id, project_id, seq, role, content, timestamp, "
        "source_message_id, content_hash, turn_index FROM messages WHERE session_id=? "
    )
    if message_limit is None:
        rows = con.execute(
            base_sql + "ORDER BY seq, COALESCE(timestamp,''), id",
            (session["id"],),
        ).fetchall()
        messages = [dict(row) for row in rows]
        session["message_count"] = len(messages)
    else:
        count_row = con.execute(
            "SELECT COUNT(*) FROM messages WHERE session_id=?", (session["id"],)
        ).fetchone()
        session["message_count"] = int(count_row[0] or 0)
        if message_limit > 0:
            rows = con.execute(
                base_sql + "ORDER BY seq DESC, COALESCE(timestamp,'') DESC, id DESC LIMIT ?",
                (session["id"], int(message_limit)),
            ).fetchall()
            messages = [dict(row) for row in reversed(rows)]
        else:
            messages = []
    session["messages"] = messages
    return session


def _load_sessions(con, project_id=None, session_ids: list[str] | None = None, message_limit=None) -> list[dict]:
    if session_ids:
        ids = [str(item) for item in session_ids if str(item)]
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        rows = con.execute(
            f"SELECT * FROM sessions WHERE id IN ({placeholders}) "
            "ORDER BY COALESCE(created_at,''), COALESCE(source_session_id,''), id",
            tuple(ids),
        ).fetchall()
    elif project_id is not None:
        rows = con.execute(
            "SELECT * FROM sessions WHERE project_id=? "
            "ORDER BY COALESCE(created_at,''), COALESCE(source_session_id,''), id",
            (project_id,),
        ).fetchall()
    else:
        rows = con.execute(
            "SELECT * FROM sessions ORDER BY COALESCE(project_id,''), COALESCE(created_at,''), "
            "COALESCE(source_session_id,''), id"
        ).fetchall()
    return [_session_payload(con, row, message_limit=message_limit) for row in rows]


# ---------------------------------------------------------------------------
# Building fresh development memory from extracted signals
# ---------------------------------------------------------------------------


def _signal_value_key(sig: dict) -> str:
    value_key = sig.get("value_key") or ""
    if value_key:
        return value_key
    return "text:" + _dedupe(sig.get("text") or "")


def _req_value(item: dict) -> str:
    meta = item.get("metadata") or {}
    return meta.get("value_key") or "text:" + _dedupe(item.get("content") or "")


def _decision_value_key(sig: dict, statement: str) -> str:
    scheme = dx._scheme_token(statement or "")
    if scheme:
        return scheme.replace(" ", "")
    value_key = sig.get("value_key") or ""
    if value_key:
        return value_key
    return "text:" + _dedupe(statement or sig.get("text") or "")


def _is_locked_row(row: dict | None) -> bool:
    if not row:
        return False
    if row.get("origin") == "user":
        return True
    meta = _loads(row.get("metadata_json"), {})
    return bool(meta.get("user_locked"))


def _fresh_memory(project_id, sessions: list[dict], draft_doc: dict) -> dict:
    project_key = _project_key(project_id)
    now = _now()
    reqs: dict[str, dict] = {}
    decs: dict[str, dict] = {}
    tasks: dict[str, dict] = {}
    conflicts: dict[str, dict] = {}
    limitations: list[str] = []

    session_order = {str(session.get("id")): idx for idx, session in enumerate(sessions)}
    session_created = {
        str(session.get("id")): session.get("created_at") or "" for session in sessions
    }

    def signal_sort_key(sig: dict):
        parsed = _parse_ts(sig.get("timestamp"))
        if parsed is None:
            parsed = _parse_ts(session_created.get(sig.get("session_id"), ""))
        return (
            parsed is None,
            parsed or 0.0,
            session_order.get(sig.get("session_id"), 0),
            sig.get("seq") if isinstance(sig.get("seq"), int) else 0,
            sig.get("signal_index") or 0,
        )

    signals = sorted(draft_doc.get("signals") or [], key=signal_sort_key)

    last_topic = {"key": "", "text": ""}
    topic_state: dict[str, dict] = {}
    last_draft_req: str | None = None
    last_draft_dec: str | None = None
    last_draft_message_id: str = ""
    sequence = {"req": 0, "dec": 0}

    def resolve_req_topic(sig: dict, *, allow_inherit: bool = True):
        topic_key = sig.get("topic_key") or ""
        topic_text = _clean(sig.get("topic_text") or "")
        explicit = bool(topic_key and topic_key != "req:")
        if explicit:
            if not topic_text:
                topic_text = topic_key[4:] if topic_key.startswith("req:") else topic_key
            return topic_key, topic_text, True
        if allow_inherit and last_topic["key"]:
            return last_topic["key"], last_topic["text"], False
        content = _clean(sig.get("text") or sig.get("statement") or "")
        fallback_text = _truncate(content, 60)
        return "req:" + _dedupe(content), fallback_text, False

    def make_requirement(
        sig: dict,
        *,
        kind: str,
        status: str,
        topic_key: str,
        topic_text: str,
        value_key: str,
        confirmed_by: str | None = None,
        confidence: str | None = None,
        supersedes: str | None = None,
        content: str | None = None,
        rationale: str | None = None,
    ) -> dict:
        sequence["req"] += 1
        base = (
            project_key,
            kind,
            topic_key,
            value_key,
            sig.get("message_id") or "",
            sig.get("seq"),
        )
        rid = _id("req", *base)
        suffix = 2
        while rid in reqs:
            suffix += 1
            rid = _id("req", *base, suffix)
        meta = {
            "topic_text": topic_text or "",
            "value_key": value_key or "",
            "values": list(sig.get("values") or []),
            "signal_type": sig.get("signal_type"),
            "primary_message_id": sig.get("message_id") or "",
            "source_session_id": sig.get("source_session_id") or "",
            "timestamp": sig.get("timestamp"),
            "user_locked": False,
            "last_action": "extracted",
        }
        timestamp = sig.get("timestamp")
        created_at = timestamp if isinstance(timestamp, str) and timestamp else now
        item = {
            "id": rid,
            "project_id": project_id,
            "content": _clean(content if content is not None else (sig.get("text") or "")),
            "status": status,
            "confirmed_by": confirmed_by,
            "evidence": [_ev_from_signal(sig)],
            "created_at": created_at,
            "updated_at": now,
            "kind": kind,
            "topic_key": topic_key,
            "source": sig.get("source") or "",
            "session_id": sig.get("session_id") or "",
            "message_id": sig.get("message_id") or "",
            "turn_index": None,
            "rationale": rationale,
            "confidence": confidence or sig.get("confidence") or "medium",
            "supersedes": supersedes,
            "superseded_by": None,
            "rejected_by": None,
            "origin": "extracted",
            "metadata": meta,
        }
        reqs[rid] = item
        return item

    def make_decision(
        sig: dict,
        *,
        status: str,
        topic_key: str,
        topic_text: str,
        value_key: str,
        statement: str,
        confirmed_by: str | None = None,
        confidence: str | None = None,
        supersedes: str | None = None,
        rationale: str | None = None,
    ) -> dict:
        sequence["dec"] += 1
        base = (
            project_key,
            topic_key,
            value_key,
            sig.get("message_id") or "",
            sig.get("seq"),
        )
        did = _id("dec", *base)
        suffix = 2
        while did in decs:
            suffix += 1
            did = _id("dec", *base, suffix)
        timestamp = sig.get("timestamp")
        created_at = timestamp if isinstance(timestamp, str) and timestamp else now
        meta = {
            "topic_text": topic_text or "",
            "value_key": value_key or "",
            "values": list(sig.get("values") or []),
            "signal_type": sig.get("signal_type"),
            "primary_message_id": sig.get("message_id") or "",
            "source_session_id": sig.get("source_session_id") or "",
            "timestamp": timestamp,
            "user_locked": False,
            "last_action": "extracted",
        }
        item = {
            "id": did,
            "project_id": project_id,
            "title": _truncate(topic_text or statement, 60),
            "statement": _clean(statement or sig.get("text") or ""),
            "status": status,
            "confirmed_by": confirmed_by,
            "evidence": [_ev_from_signal(sig)],
            "created_at": created_at,
            "updated_at": now,
            "topic_key": topic_key,
            "source": sig.get("source") or "",
            "session_id": sig.get("session_id") or "",
            "message_id": sig.get("message_id") or "",
            "turn_index": None,
            "rationale": rationale or sig.get("rationale"),
            "confidence": confidence or sig.get("confidence") or "medium",
            "decided_at": created_at if status == "active" else None,
            "supersedes": supersedes,
            "superseded_by": None,
            "rejected_by": None,
            "origin": "extracted",
            "metadata": meta,
        }
        decs[did] = item
        return item

    def create_conflict(
        kind: str,
        topic_key: str,
        summary: str,
        *,
        req_ids: list[str] | None = None,
        dec_ids: list[str] | None = None,
        evidence: list[dict] | None = None,
    ) -> dict:
        req_ids = sorted(req_ids or [])
        dec_ids = sorted(dec_ids or [])
        cid = _id("conf", project_key, kind, topic_key or "", *req_ids, *dec_ids)
        if cid in conflicts:
            return conflicts[cid]
        conflict = {
            "id": cid,
            "project_id": project_id,
            "kind": kind,
            "topic_key": topic_key or "",
            "summary": summary,
            "status": "open",
            "severity": "warning",
            "requirement_ids": req_ids,
            "decision_ids": dec_ids,
            "evidence": evidence or [],
            "resolution": None,
            "origin": "extracted",
            "created_at": now,
            "updated_at": now,
        }
        conflicts[cid] = conflict
        return conflict

    def ambiguous_order(existing: dict, sig: dict) -> bool:
        if str(existing.get("session_id") or "") == str(sig.get("session_id") or ""):
            return False
        existing_ts = (existing.get("metadata") or {}).get("timestamp")
        sig_ts = sig.get("timestamp")
        if isinstance(existing_ts, str) and isinstance(sig_ts, str) and existing_ts and sig_ts:
            if existing_ts == sig_ts:
                return True
            a, b = _parse_ts(existing_ts), _parse_ts(sig_ts)
            return a is not None and b is not None and a == b
        return False

    def find_active_decision(topic_key: str) -> dict | None:
        candidates = [
            item
            for item in decs.values()
            if item.get("topic_key") == topic_key and item.get("status") in ("active", "conflicted")
        ]
        if not candidates:
            return None
        candidates.sort(key=lambda item: (item.get("created_at") or "", item.get("id") or ""))
        return candidates[-1]

    def find_active(kind: str, topic_key: str) -> dict | None:
        state = topic_state.get(topic_key) or {}
        active_id = state.get("active")
        if active_id and active_id in reqs:
            item = reqs[active_id]
            if item.get("kind") == kind and item.get("status") in ("active", "conflicted"):
                return item
        candidates = [
            item
            for item in reqs.values()
            if item.get("kind") == kind
            and item.get("topic_key") == topic_key
            and item.get("status") in ("active", "conflicted")
        ]
        if candidates:
            candidates.sort(key=lambda item: (item.get("created_at") or "", item.get("id") or ""))
            return candidates[-1]
        return None

    def mark_superseded(item: dict, new_id: str | None) -> None:
        if item.get("status") in ("rejected", "superseded"):
            return
        item["status"] = "superseded"
        item["superseded_by"] = new_id
        item["updated_at"] = now
        item["metadata"]["last_action"] = "superseded"

    def remove_pending_draft(state_type: str, item_id: str) -> None:
        nonlocal last_draft_req, last_draft_dec
        if state_type == "req" and last_draft_req == item_id:
            last_draft_req = None
        if state_type == "dec" and last_draft_dec == item_id:
            last_draft_dec = None

    def activate_requirement(target: dict, sig: dict, *, old_active: dict | None = None) -> None:
        if old_active and old_active.get("id") != target.get("id"):
            mark_superseded(old_active, target["id"])
            if target.get("supersedes") is None:
                target["supersedes"] = old_active["id"]
        target["status"] = "active"
        target["confirmed_by"] = "user"
        target["confidence"] = "high"
        target["superseded_by"] = None
        target["rejected_by"] = None
        target["updated_at"] = now
        target["metadata"]["last_action"] = "accepted"
        _append_evidence(target, _ev_from_signal(sig))
        topic_state.setdefault(target["topic_key"], {})["active"] = target["id"]
        remove_pending_draft("req", target["id"])

    def activate_decision(target: dict, sig: dict, *, old_active: dict | None = None) -> None:
        if old_active and old_active.get("id") != target.get("id"):
            mark_superseded(old_active, target["id"])
            if target.get("supersedes") is None:
                target["supersedes"] = old_active["id"]
        target["status"] = "active"
        target["confirmed_by"] = "user"
        target["confidence"] = "high"
        target["superseded_by"] = None
        target["rejected_by"] = None
        target["updated_at"] = now
        target["decided_at"] = target.get("decided_at") or sig.get("timestamp") or now
        target["metadata"]["last_action"] = "decided"
        _append_evidence(target, _ev_from_signal(sig))
        topic_state.setdefault(target["topic_key"], {})["decision_active"] = target["id"]
        remove_pending_draft("dec", target["id"])

    def reject_item(item: dict, sig: dict, owner_type: str) -> None:
        item["status"] = "rejected"
        item["rejected_by"] = "user"
        item["confirmed_by"] = None
        item["updated_at"] = now
        item["metadata"]["last_action"] = "rejected"
        item["metadata"]["rejected_at"] = now
        item["metadata"]["rejection_quote"] = sig.get("quote") or sig.get("text") or ""
        _append_evidence(item, _ev_from_signal(sig))
        state = topic_state.get(item.get("topic_key") or "") or {}
        if owner_type == "requirement" and state.get("active") == item["id"]:
            state["active"] = None
        if owner_type == "decision" and state.get("decision_active") == item["id"]:
            state["decision_active"] = None
        remove_pending_draft("req" if owner_type == "requirement" else "dec", item["id"])

    # ------------------------------------------------------------------
    # Main signal state machine
    # ------------------------------------------------------------------

    for sig in signals:
        signal_type = sig.get("signal_type") or ""
        kind = sig.get("kind") or "requirement"
        role = sig.get("role") or ""
        if signal_type == "decision" or kind == "decision":
            statement = _clean(sig.get("statement") or sig.get("text") or "")
            if not statement:
                continue
            topic_key = sig.get("topic_key") or ("dec:" + _dedupe(statement))
            topic_text = _clean(sig.get("topic_text") or "")
            if not topic_text and topic_key.startswith("dec:"):
                topic_text = topic_key[4:]
            value_key = _decision_value_key(sig, statement)
            status_hint = sig.get("status_hint") or ("active" if role == "user" else "draft")
            is_active = role == "user" and status_hint == "active"
            state = topic_state.setdefault(topic_key, {})
            old_active_id = state.get("decision_active")
            old_active = decs.get(old_active_id) if old_active_id else None
            if old_active and old_active.get("status") not in ("active", "conflicted"):
                old_active = None

            # exact duplicate active decision -> just attach evidence
            if is_active and old_active and _req_value(old_active).replace("text:", "") == value_key.replace("text:", ""):
                _append_evidence(old_active, _ev_from_signal(sig))
                continue

            # find a matching draft suggestion (AI proposed / earlier user draft)
            matching_draft = None
            for item in decs.values():
                if (
                    item.get("topic_key") == topic_key
                    and item.get("status") == "draft"
                    and (item.get("metadata") or {}).get("value_key") == value_key
                ):
                    matching_draft = item
            if is_active:
                if matching_draft is not None:
                    activate_decision(matching_draft, sig, old_active=old_active)
                    continue
                if old_active and ambiguous_order(old_active, sig):
                    incoming = make_decision(
                        sig,
                        status="conflicted",
                        topic_key=topic_key,
                        topic_text=topic_text,
                        value_key=value_key,
                        statement=statement,
                        rationale=sig.get("rationale"),
                    )
                    old_active["status"] = "conflicted"
                    old_active["updated_at"] = now
                    state["decision_active"] = None
                    create_conflict(
                        "decision_conflict",
                        topic_key,
                        f"决策主题「{topic_text or topic_key}」在相同时间出现相互冲突的决定："
                        f"{old_active['statement']} / {incoming['statement']}",
                        dec_ids=[old_active["id"], incoming["id"]],
                        evidence=[_ev_from_signal(sig)],
                    )
                    continue
                new_item = make_decision(
                    sig,
                    status="active",
                    topic_key=topic_key,
                    topic_text=topic_text,
                    value_key=value_key,
                    statement=statement,
                    confirmed_by="user",
                    confidence="high",
                    supersedes=old_active["id"] if old_active else None,
                    rationale=sig.get("rationale"),
                )
                if old_active:
                    mark_superseded(old_active, new_item["id"])
                for draft in decs.values():
                    if (
                        draft["id"] != new_item["id"]
                        and draft.get("topic_key") == topic_key
                        and draft.get("status") == "draft"
                        and (draft.get("metadata") or {}).get("value_key") != value_key
                    ):
                        mark_superseded(draft, new_item["id"])
                        remove_pending_draft("dec", draft["id"])
                state["decision_active"] = new_item["id"]
                state["last"] = new_item["id"]
                continue

            # assistant proposal or draft decision
            if old_active and _req_value(old_active).replace("text:", "") == value_key.replace("text:", ""):
                continue
            if matching_draft is not None:
                _append_evidence(matching_draft, _ev_from_signal(sig))
                continue
            draft = make_decision(
                sig,
                status="draft",
                topic_key=topic_key,
                topic_text=topic_text,
                value_key=value_key,
                statement=statement,
                confidence=sig.get("confidence") or "low",
                rationale=sig.get("rationale"),
            )
            last_draft_dec = draft["id"]
            last_draft_message_id = sig.get("message_id") or ""
            state["last_draft"] = draft["id"]
            continue

        if signal_type == "rejection":
            values = [str(v) for v in (sig.get("values") or []) if v]
            topic_key = sig.get("topic_key") or ""
            targets: list[tuple[str, dict]] = []
            if values:
                for owner_type, bucket in (("requirement", reqs), ("decision", decs)):
                    for item in bucket.values():
                        if item.get("status") in ("rejected", "superseded"):
                            continue
                        meta = item.get("metadata") or {}
                        item_values = [str(v) for v in (meta.get("values") or []) if v]
                        item_vk = str(meta.get("value_key") or "")
                        if any(
                            value in item_values
                            or value == item_vk
                            or value in item_vk.split("+")
                            for value in values
                        ):
                            targets.append((owner_type, item))
            if not targets and topic_key and topic_key.startswith("req:"):
                candidates = [
                    item
                    for item in list(reqs.values()) + list(decs.values())
                    if item.get("topic_key") == topic_key and item.get("status") in ("draft", "conflicted", "unresolved")
                ]
                if candidates:
                    targets.append(("requirement" if candidates[-1] in reqs.values() else "decision", candidates[-1]))
            if not targets and last_draft_message_id:
                for owner_type, bucket in (("requirement", reqs), ("decision", decs)):
                    for item in bucket.values():
                        if (
                            item.get("message_id") == last_draft_message_id
                            and item.get("status") in ("draft", "unresolved")
                        ):
                            targets.append((owner_type, item))
            if not targets:
                limitation = f"rejection_without_target:{_truncate(sig.get('text') or '', 60)}"
                if limitation not in limitations:
                    limitations.append(limitation)
                continue
            for owner_type, item in targets:
                reject_item(item, sig, owner_type)
            continue

        if kind == "issue" or signal_type == "unresolved":
            content = _clean(sig.get("text") or "")
            if not content:
                continue
            topic_key = sig.get("topic_key") or ("issue:" + _dedupe(content))
            topic_text = _clean(sig.get("topic_text") or "")
            if topic_key.startswith("issue:") and topic_text:
                topic_key = "req:" + _dedupe(topic_text)
            duplicate = None
            for item in reqs.values():
                if (
                    item.get("kind") == "issue"
                    and item.get("status") == "unresolved"
                    and item.get("topic_key") == topic_key
                    and _dedupe(item.get("content")) == _dedupe(content)
                ):
                    duplicate = item
                    break
            if duplicate is not None:
                _append_evidence(duplicate, _ev_from_signal(sig))
                continue
            issue = make_requirement(
                sig,
                kind="issue",
                status="unresolved",
                topic_key=topic_key,
                topic_text=topic_text,
                value_key=_signal_value_key(sig),
                confidence=sig.get("confidence") or "medium",
            )
            active = find_active("requirement", topic_key) if topic_key.startswith("req:") else None
            if active is not None:
                create_conflict(
                    "unresolved_topic",
                    topic_key,
                    f"主题「{topic_text or topic_key}」存在未决问题：{content}",
                    req_ids=[active["id"], issue["id"]],
                    evidence=[_ev_from_signal(sig)],
                )
            continue

        if signal_type == "acceptance":
            target_req = None
            if last_draft_req and last_draft_req in reqs and reqs[last_draft_req].get("status") == "draft":
                target_req = reqs[last_draft_req]
            if target_req is None:
                for item in reversed(list(reqs.values())):
                    if item.get("kind") == "requirement" and item.get("status") == "draft":
                        target_req = item
                        break
            if target_req is not None:
                old_active = find_active("requirement", target_req.get("topic_key") or "")
                activate_requirement(target_req, sig, old_active=old_active)
                if not last_topic["key"] and target_req.get("topic_key"):
                    last_topic = {
                        "key": target_req["topic_key"],
                        "text": (target_req.get("metadata") or {}).get("topic_text") or "",
                    }
                # Confirm the matching decision draft from the same proposal if present.
                for decision in decs.values():
                    if (
                        decision.get("status") == "draft"
                        and decision.get("topic_key") == target_req.get("topic_key")
                        and (decision.get("metadata") or {}).get("value_key")
                        == (target_req.get("metadata") or {}).get("value_key")
                    ):
                        activate_decision(decision, sig, old_active=find_active_decision(decision.get("topic_key") or ""))
                continue
            target_dec = None
            if last_draft_dec and last_draft_dec in decs and decs[last_draft_dec].get("status") == "draft":
                target_dec = decs[last_draft_dec]
            if target_dec is not None:
                activate_decision(target_dec, sig, old_active=find_active_decision(target_dec.get("topic_key") or ""))
                continue
            limitation = "acceptance_without_draft"
            if limitation not in limitations:
                limitations.append(limitation)
            continue

        # Requirement / constraint signals
        if kind == "constraint":
            content = _clean(sig.get("text") or "")
            if not content:
                continue
            topic_key = sig.get("topic_key") or ("constraint:" + _dedupe(content))
            topic_text = _clean(sig.get("topic_text") or "") or _truncate(content, 60)
            duplicate = None
            for item in reqs.values():
                if (
                    item.get("kind") == "constraint"
                    and item.get("status") == "active"
                    and _dedupe(item.get("content")) == _dedupe(content)
                ):
                    duplicate = item
                    break
            if duplicate is not None:
                _append_evidence(duplicate, _ev_from_signal(sig))
                continue
            make_requirement(
                sig,
                kind="constraint",
                status="active" if role == "user" else "draft",
                topic_key=topic_key,
                topic_text=topic_text,
                value_key=_signal_value_key(sig),
                confirmed_by="user" if role == "user" else None,
                confidence=sig.get("confidence") or "high",
            )
            continue

        if role == "assistant" or signal_type == "suggestion":
            topic_key, topic_text, explicit = resolve_req_topic(sig, allow_inherit=bool(last_topic["key"]))
            value_key = _signal_value_key(sig)
            active = find_active("requirement", topic_key)
            if active is not None and _req_value(active) == value_key:
                continue
            matching_draft = None
            for item in reqs.values():
                if (
                    item.get("kind") == "requirement"
                    and item.get("topic_key") == topic_key
                    and item.get("status") == "draft"
                    and _req_value(item) == value_key
                ):
                    matching_draft = item
                    break
            if matching_draft is not None:
                _append_evidence(matching_draft, _ev_from_signal(sig))
                continue
            draft = make_requirement(
                sig,
                kind="requirement",
                status="draft",
                topic_key=topic_key,
                topic_text=topic_text,
                value_key=value_key,
                confidence=sig.get("confidence") or "low",
            )
            last_draft_req = draft["id"]
            last_draft_message_id = sig.get("message_id") or ""
            topic_state.setdefault(topic_key, {})["last_draft"] = draft["id"]
            continue

        # User requirement / requirement_change
        content = _clean(sig.get("text") or "")
        if not content:
            continue
        topic_key, topic_text, explicit = resolve_req_topic(sig, allow_inherit=True)
        if explicit and topic_text:
            last_topic = {"key": topic_key, "text": topic_text}
        value_key = _signal_value_key(sig)
        state = topic_state.setdefault(topic_key, {"active": None})
        old_active = find_active("requirement", topic_key)
        if old_active is not None and _req_value(old_active) == value_key:
            _append_evidence(old_active, _ev_from_signal(sig))
            if explicit and topic_text:
                old_active.setdefault("metadata", {})["topic_text"] = topic_text
            continue

        matching_draft = None
        for item in reqs.values():
            if (
                item.get("kind") == "requirement"
                and item.get("topic_key") == topic_key
                and item.get("status") == "draft"
                and _req_value(item) == value_key
            ):
                matching_draft = item
                break
        if matching_draft is not None:
            if explicit and topic_text:
                matching_draft.setdefault("metadata", {})["topic_text"] = topic_text
            activate_requirement(matching_draft, sig, old_active=old_active)
            continue

        if old_active is not None and ambiguous_order(old_active, sig):
            incoming = make_requirement(
                sig,
                kind="requirement",
                status="conflicted",
                topic_key=topic_key,
                topic_text=topic_text,
                value_key=value_key,
                confidence="high",
            )
            old_active["status"] = "conflicted"
            old_active["updated_at"] = now
            state["active"] = None
            create_conflict(
                "value_conflict",
                topic_key,
                f"同一主题「{topic_text or topic_key}」在相同时间出现相互冲突的需求："
                f"{old_active['content']} / {incoming['content']}",
                req_ids=[old_active["id"], incoming["id"]],
                evidence=[_ev_from_signal(sig)],
            )
            continue

        new_item = make_requirement(
            sig,
            kind="requirement",
            status="active",
            topic_key=topic_key,
            topic_text=topic_text,
            value_key=value_key,
            confirmed_by="user",
            confidence="high",
            supersedes=old_active["id"] if old_active else None,
        )
        if old_active is not None:
            mark_superseded(old_active, new_item["id"])
        for draft in reqs.values():
            if (
                draft["id"] != new_item["id"]
                and draft.get("kind") == "requirement"
                and draft.get("topic_key") == topic_key
                and draft.get("status") == "draft"
                and _req_value(draft) != value_key
            ):
                mark_superseded(draft, new_item["id"])
                remove_pending_draft("req", draft["id"])
        state["active"] = new_item["id"]
        state["last"] = new_item["id"]
        last_topic = {"key": topic_key, "text": topic_text}

    # ------------------------------------------------------------------
    # Tasks from draft extraction
    # ------------------------------------------------------------------

    for item in draft_doc.get("items") or []:
        if item.get("kind") != "task":
            continue
        title = _clean(item.get("text") or "")
        if not title:
            continue
        task_kind = item.get("task_kind") or "current"
        tid = _id("task", project_key, task_kind, _dedupe(title))
        if tid in tasks:
            evidence = item.get("evidence") or []
            if evidence:
                _append_evidence(tasks[tid], _normalize_evidence(evidence[0], quote_fallback=title))
            continue
        evidence = [_normalize_evidence(ev) for ev in (item.get("evidence") or []) if isinstance(ev, dict)]
        if not evidence:
            evidence = [_normalize_evidence({"quote": title}, quote_fallback=title)]
        primary = evidence[0]
        timestamp = primary.get("timestamp") or now
        meta = {
            "task_kind": task_kind,
            "confidence": item.get("confidence") or "medium",
            "source": item.get("source") or "",
            "session_id": item.get("session_id") or "",
            "message_id": item.get("message_id") or "",
            "primary_message_id": primary.get("message_id") or "",
            "user_locked": False,
            "last_action": "extracted",
        }
        tasks[tid] = {
            "id": tid,
            "project_id": project_id,
            "title": _truncate(title, dx.MAX_TEXT),
            "status": "draft",
            "detail_json": _dumps(
                {
                    "task_kind": task_kind,
                    "confidence": item.get("confidence") or "medium",
                    "evidence": evidence,
                    "source": item.get("source") or "",
                    "session_id": item.get("session_id") or "",
                    "message_id": item.get("message_id") or "",
                    "metadata": meta,
                }
            ),
            "created_at": timestamp,
            "updated_at": now,
            "source": item.get("source") or "",
            "session_id": item.get("session_id") or "",
            "message_id": item.get("message_id") or "",
            "evidence": evidence,
            "confidence": item.get("confidence") or "medium",
            "task_kind": task_kind,
            "origin": "extracted",
            "metadata": meta,
        }
    if len(tasks) > 300:
        keep_ids = list(tasks.keys())[:300]
        tasks = {tid: tasks[tid] for tid in keep_ids}
        if "task_limit_reached" not in limitations:
            limitations.append("task_limit_reached")

    return {
        "requirements": reqs,
        "decisions": decs,
        "tasks": tasks,
        "conflicts": conflicts,
        "limitations": limitations,
    }


# ---------------------------------------------------------------------------
# Persistence / merge with user-locked rows
# ---------------------------------------------------------------------------


def _item_row(columns, item: dict) -> dict:
    now = _now()
    if "evidence_json" in columns:
        evidence_json = _dumps(item.get("evidence") or [])
    else:
        evidence_json = None
    if "metadata_json" in columns:
        metadata_json = _dumps(item.get("metadata") or {})
    else:
        metadata_json = None
    row = {
        "id": item.get("id"),
        "project_id": item.get("project_id"),
        "content": item.get("content"),
        "status": item.get("status"),
        "confirmed_by": item.get("confirmed_by"),
        "evidence_json": evidence_json,
        "created_at": item.get("created_at") or now,
        "updated_at": item.get("updated_at") or now,
        "kind": item.get("kind"),
        "topic_key": item.get("topic_key"),
        "source": item.get("source"),
        "session_id": item.get("session_id"),
        "message_id": item.get("message_id"),
        "turn_index": item.get("turn_index"),
        "rationale": item.get("rationale"),
        "confidence": item.get("confidence"),
        "supersedes": item.get("supersedes"),
        "superseded_by": item.get("superseded_by"),
        "rejected_by": item.get("rejected_by"),
        "origin": item.get("origin") or "extracted",
        "metadata_json": metadata_json,
        "title": item.get("title"),
        "statement": item.get("statement"),
        "decided_at": item.get("decided_at"),
        "detail_json": item.get("detail_json"),
    }
    return {col: row.get(col) for col in columns}


def _conflict_row(conflict: dict) -> dict:
    now = _now()
    return {
        "id": conflict.get("id"),
        "project_id": conflict.get("project_id"),
        "kind": conflict.get("kind"),
        "topic_key": conflict.get("topic_key"),
        "summary": conflict.get("summary"),
        "status": conflict.get("status") or "open",
        "severity": conflict.get("severity") or "warning",
        "requirement_ids_json": _dumps(conflict.get("requirement_ids") or []),
        "decision_ids_json": _dumps(conflict.get("decision_ids") or []),
        "evidence_json": _dumps(conflict.get("evidence") or []),
        "resolution": conflict.get("resolution"),
        "origin": conflict.get("origin") or "extracted",
        "created_at": conflict.get("created_at") or now,
        "updated_at": conflict.get("updated_at") or now,
    }


def _upsert_row(con, table: str, columns, row: dict) -> None:
    con.execute(
        f"INSERT OR REPLACE INTO {table} ({','.join(columns)}) "
        f"VALUES ({','.join('?' for _ in columns)})",
        tuple(row.get(col) for col in columns),
    )


def _project_counts(con, project_id) -> dict:
    clause, args = _project_clause(project_id)
    req_status = {status: 0 for status in STATUSES}
    req_status.update(
        {
            row[0]: row[1]
            for row in con.execute(
                f"SELECT status, COUNT(*) FROM requirements WHERE {clause} GROUP BY status", args
            ).fetchall()
        }
    )
    req_kind = {kind: 0 for kind in KINDS}
    req_kind.update(
        {
            row[0]: row[1]
            for row in con.execute(
                f"SELECT kind, COUNT(*) FROM requirements WHERE {clause} GROUP BY kind", args
            ).fetchall()
        }
    )
    dec_status = {status: 0 for status in STATUSES}
    dec_status.update(
        {
            row[0]: row[1]
            for row in con.execute(
                f"SELECT status, COUNT(*) FROM decisions WHERE {clause} GROUP BY status", args
            ).fetchall()
        }
    )
    task_count = con.execute(f"SELECT COUNT(*) FROM tasks WHERE {clause}", args).fetchone()[0]
    conflict_rows = con.execute(
        f"SELECT status, COUNT(*) FROM memory_conflicts WHERE {clause} GROUP BY status", args
    ).fetchall()
    return {
        "requirements": sum(req_status.values()),
        "requirements_by_status": req_status,
        "requirements_by_kind": req_kind,
        "decisions": sum(dec_status.values()),
        "decisions_by_status": dec_status,
        "tasks": task_count,
        "conflicts": sum(row[1] for row in conflict_rows),
        "conflicts_by_status": {row[0]: row[1] for row in conflict_rows},
        "evidence": con.execute(f"SELECT COUNT(*) FROM evidence WHERE {clause}", args).fetchone()[0],
    }


def _persist_group(con, project_id, fresh: dict, draft: dict, now: str) -> dict:
    clause, args = _project_clause(project_id)
    existing_req = {
        row["id"]: dict(row)
        for row in con.execute(f"SELECT * FROM requirements WHERE {clause}", args).fetchall()
    }
    existing_dec = {
        row["id"]: dict(row)
        for row in con.execute(f"SELECT * FROM decisions WHERE {clause}", args).fetchall()
    }
    existing_task = {
        row["id"]: dict(row)
        for row in con.execute(f"SELECT * FROM tasks WHERE {clause}", args).fetchall()
    }
    existing_conf = {
        row["id"]: dict(row)
        for row in con.execute(f"SELECT * FROM memory_conflicts WHERE {clause}", args).fetchall()
    }

    locked_req = {rid for rid, row in existing_req.items() if _is_locked_row(row)}
    locked_dec = {did for did, row in existing_dec.items() if _is_locked_row(row)}
    locked_task = {
        tid
        for tid, row in existing_task.items()
        if row.get("origin") == "user"
    }

    counts = {
        "requirements": {"created": 0, "updated": 0, "preserved_locked": 0, "removed": 0},
        "decisions": {"created": 0, "updated": 0, "preserved_locked": 0, "removed": 0},
        "tasks": {"created": 0, "updated": 0, "preserved_locked": 0, "removed": 0},
        "conflicts": {"created": 0, "updated": 0, "preserved_locked": 0, "removed": 0},
        "evidence_written": 0,
    }

    # Requirements
    fresh_reqs = fresh.get("requirements") or {}
    for rid, item in fresh_reqs.items():
        if rid in locked_req:
            counts["requirements"]["preserved_locked"] += 1
            continue
        row = _item_row(REQ_COLUMNS, item)
        con.execute("DELETE FROM evidence WHERE owner_type='requirement' AND owner_id=?", (rid,))
        _upsert_row(con, "requirements", REQ_COLUMNS, row)
        counts["requirements"]["created" if rid not in existing_req else "updated"] += 1
        counts["evidence_written"] += _insert_evidence_rows(
            con, "requirement", rid, project_id, item.get("evidence") or [], now
        )
    for rid in list(existing_req):
        if rid not in fresh_reqs and rid not in locked_req:
            con.execute("DELETE FROM requirements WHERE id=?", (rid,))
            con.execute("DELETE FROM evidence WHERE owner_type='requirement' AND owner_id=?", (rid,))
            counts["requirements"]["removed"] += 1

    # Decisions
    fresh_decs = fresh.get("decisions") or {}
    for did, item in fresh_decs.items():
        if did in locked_dec:
            counts["decisions"]["preserved_locked"] += 1
            continue
        row = _item_row(DEC_COLUMNS, item)
        con.execute("DELETE FROM evidence WHERE owner_type='decision' AND owner_id=?", (did,))
        _upsert_row(con, "decisions", DEC_COLUMNS, row)
        counts["decisions"]["created" if did not in existing_dec else "updated"] += 1
        counts["evidence_written"] += _insert_evidence_rows(
            con, "decision", did, project_id, item.get("evidence") or [], now
        )
    for did in list(existing_dec):
        if did not in fresh_decs and did not in locked_dec:
            con.execute("DELETE FROM decisions WHERE id=?", (did,))
            con.execute("DELETE FROM evidence WHERE owner_type='decision' AND owner_id=?", (did,))
            counts["decisions"]["removed"] += 1

    # Tasks
    fresh_tasks = fresh.get("tasks") or {}
    for tid, item in fresh_tasks.items():
        if tid in locked_task:
            counts["tasks"]["preserved_locked"] += 1
            continue
        row = _item_row(TASK_COLUMNS, item)
        con.execute("DELETE FROM evidence WHERE owner_type='task' AND owner_id=?", (tid,))
        _upsert_row(con, "tasks", TASK_COLUMNS, row)
        counts["tasks"]["created" if tid not in existing_task else "updated"] += 1
        counts["evidence_written"] += _insert_evidence_rows(
            con, "task", tid, project_id, item.get("evidence") or [], now
        )
    for tid in list(existing_task):
        if tid not in fresh_tasks and tid not in locked_task:
            con.execute("DELETE FROM tasks WHERE id=?", (tid,))
            con.execute("DELETE FROM evidence WHERE owner_type='task' AND owner_id=?", (tid,))
            counts["tasks"]["removed"] += 1

    # Conflicts: preserve resolved/user conflicts, refresh open extracted conflicts
    fresh_conflicts = fresh.get("conflicts") or {}
    for cid, conflict in fresh_conflicts.items():
        existing = existing_conf.get(cid)
        if existing and (existing.get("status") == "resolved" or existing.get("origin") == "user"):
            counts["conflicts"]["preserved_locked"] += 1
            continue
        _upsert_row(con, "memory_conflicts", CONFLICT_COLUMNS, _conflict_row(conflict))
        counts["conflicts"]["created" if cid not in existing_conf else "updated"] += 1
        counts["evidence_written"] += _insert_evidence_rows(
            con, "conflict", cid, project_id, conflict.get("evidence") or [], now
        )
    for cid, existing in existing_conf.items():
        if cid in fresh_conflicts:
            continue
        if existing.get("status") == "resolved" or existing.get("origin") == "user":
            continue
        con.execute("DELETE FROM memory_conflicts WHERE id=?", (cid,))
        con.execute("DELETE FROM evidence WHERE owner_type='conflict' AND owner_id=?", (cid,))
        counts["conflicts"]["removed"] += 1

    scope_key = f"project:{_project_key(project_id) or '__unassigned__'}"
    summary = {
        "draft": {
            "summary": draft.get("summary") or {},
            "limitations": draft.get("limitations") or [],
        },
        "merge": counts,
        "counts": _project_counts(con, project_id),
    }
    limitations = list(dict.fromkeys((draft.get("limitations") or []) + (fresh.get("limitations") or [])))
    ext_id = _id("ext", scope_key)
    existing_ext = con.execute(
        "SELECT created_at FROM memory_extractions WHERE id=?", (ext_id,)
    ).fetchone()
    created_at = existing_ext[0] if existing_ext else now
    con.execute(
        "INSERT OR REPLACE INTO memory_extractions "
        "(id, project_id, scope_key, rules_version, summary_json, limitations_json, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            ext_id,
            project_id,
            scope_key,
            dx.MULTI_RULES_VERSION,
            _dumps(summary),
            _dumps(limitations),
            created_at,
            now,
        ),
    )
    counts["counts"] = summary["counts"]
    counts["limitations"] = limitations
    counts["extraction_id"] = ext_id
    return counts


# ---------------------------------------------------------------------------
# Public extraction API
# ---------------------------------------------------------------------------


def extract_memory(db_path: Path, *, project_id: str | None = None, session_ids: list[str] | None = None) -> dict:
    """Extract development memory for one project, selected sessions or all data."""
    db_path = Path(db_path)
    us.ensure_schema(db_path)
    if not db_path.is_file():
        raise MemoryError("db_missing", "统一数据库不存在")

    con = us.connect_readonly(db_path)
    try:
        sessions = _load_sessions(con, project_id=project_id, session_ids=session_ids)
    finally:
        con.close()

    groups: dict[str | None, list[dict]] = {}
    if session_ids:
        for session in sessions:
            groups.setdefault(session.get("project_id"), []).append(session)
    elif project_id is not None:
        groups[project_id] = sessions
    else:
        groups = {}
        for session in sessions:
            groups.setdefault(session.get("project_id"), []).append(session)

    now = _now()
    per_project: list[dict] = []
    limitations: list[str] = []
    totals = {
        "requirements": {"created": 0, "updated": 0, "preserved_locked": 0, "removed": 0},
        "decisions": {"created": 0, "updated": 0, "preserved_locked": 0, "removed": 0},
        "tasks": {"created": 0, "updated": 0, "preserved_locked": 0, "removed": 0},
        "conflicts": {"created": 0, "updated": 0, "preserved_locked": 0, "removed": 0},
        "evidence_written": 0,
    }
    source_counts: dict[str, int] = {}
    sessions_total = 0
    messages_total = 0

    if not groups:
        groups = {project_id: []}

    for group_project_id, group_sessions in groups.items():
        group_sessions = sorted(
            group_sessions,
            key=lambda s: (
                s.get("created_at") or "",
                s.get("source") or "",
                s.get("id") or "",
            ),
        )
        draft = dx.extract_unified_drafts(group_sessions)
        fresh = _fresh_memory(group_project_id, group_sessions, draft)

        def _persist(con, fresh=fresh, draft=draft, group_project_id=group_project_id, now=now):
            return _persist_group(con, group_project_id, fresh, draft, now)

        result = us.run_write(db_path, _persist, ensure=False)
        for bucket in ("requirements", "decisions", "tasks", "conflicts"):
            for key in ("created", "updated", "preserved_locked", "removed"):
                totals[bucket][key] += result[bucket][key]
        totals["evidence_written"] += result["evidence_written"]

        group_limitations = list(dict.fromkeys(
            (draft.get("limitations") or []) + (fresh.get("limitations") or []) + (result.get("limitations") or [])
        ))
        for limitation in group_limitations:
            if limitation not in limitations:
                limitations.append(limitation)
        group_summary = draft.get("summary") or {}
        for source, count in (group_summary.get("sources") or {}).items():
            source_counts[source] = source_counts.get(source, 0) + int(count or 0)
        group_messages = sum(len(s.get("messages") or []) for s in group_sessions)
        sessions_total += len(group_sessions)
        messages_total += group_messages

        project_name = None
        if group_project_id:
            name_row = None
            try:
                con = us.connect_readonly(db_path)
                name_row = con.execute("SELECT name FROM projects WHERE id=?", (group_project_id,)).fetchone()
            finally:
                if con is not None:
                    con.close()
            if name_row:
                project_name = name_row[0]

        per_project.append(
            {
                "project_id": group_project_id,
                "project_name": project_name,
                "session_ids": [s.get("id") for s in group_sessions],
                "sessions_scanned": len(group_sessions),
                "messages_scanned": group_messages,
                "sources": group_summary.get("sources") or {},
                "draft_summary": group_summary,
                "merge": {
                    bucket: result[bucket]
                    for bucket in ("requirements", "decisions", "tasks", "conflicts")
                },
                "evidence_written": result["evidence_written"],
                "counts": result.get("counts") or {},
                "limitations": group_limitations,
            }
        )

    return {
        "schema_version": MEMORY_REPORT_SCHEMA,
        "generated_at": now,
        "rules_version": dx.MULTI_RULES_VERSION,
        "status": "draft",
        "canonical": False,
        "scope": {
            "project_id": project_id,
            "session_ids": session_ids or None,
        },
        "sessions_scanned": sessions_total,
        "messages_scanned": messages_total,
        "sources": source_counts,
        "merge": totals,
        "projects": per_project,
        "limitations": limitations,
    }


def extract_project_memory(db_path: Path, project_id: str | None = None) -> dict:
    return extract_memory(db_path, project_id=project_id)


# ---------------------------------------------------------------------------
# Memory view
# ---------------------------------------------------------------------------


def _parse_req_row(row: sqlite3.Row | dict, project_names: dict) -> dict:
    item = dict(row)
    item["evidence"] = _loads(item.get("evidence_json"), [])
    item["metadata"] = _loads(item.get("metadata_json"), {})
    item["status_label"] = STATUS_LABELS.get(item.get("status"), item.get("status") or "")
    item["kind_label"] = KIND_LABELS.get(item.get("kind"), item.get("kind") or "")
    item["project_name"] = project_names.get(item.get("project_id")) or ""
    item.pop("evidence_json", None)
    pop_meta = item.pop("metadata_json", None)
    item["metadata"] = _loads(pop_meta, {})
    return item


def _parse_decision_row(row: sqlite3.Row | dict, project_names: dict) -> dict:
    item = dict(row)
    item["evidence"] = _loads(item.get("evidence_json"), [])
    item["metadata"] = _loads(item.get("metadata_json"), {})
    item["status_label"] = STATUS_LABELS.get(item.get("status"), item.get("status") or "")
    item["project_name"] = project_names.get(item.get("project_id")) or ""
    item.pop("evidence_json", None)
    item.pop("metadata_json", None)
    return item


def _parse_task_row(row: sqlite3.Row | dict, project_names: dict) -> dict:
    item = dict(row)
    detail = _loads(item.get("detail_json"), {})
    item["detail"] = detail
    item["evidence"] = _loads(item.get("evidence_json"), detail.get("evidence") or [])
    item["task_kind"] = item.get("task_kind") or detail.get("task_kind") or "current"
    item["status_label"] = STATUS_LABELS.get(item.get("status"), item.get("status") or "")
    item["project_name"] = project_names.get(item.get("project_id")) or ""
    item.pop("evidence_json", None)
    item.pop("detail_json", None)
    return item


def _parse_conflict_row(row: sqlite3.Row | dict, project_names: dict) -> dict:
    item = dict(row)
    item["requirement_ids"] = _loads(item.get("requirement_ids_json"), [])
    item["decision_ids"] = _loads(item.get("decision_ids_json"), [])
    item["evidence"] = _loads(item.get("evidence_json"), [])
    item["project_name"] = project_names.get(item.get("project_id")) or ""
    for key in ("requirement_ids_json", "decision_ids_json", "evidence_json"):
        item.pop(key, None)
    return item


def _project_name_map(con) -> dict:
    return {row[0]: row[1] for row in con.execute("SELECT id, name FROM projects").fetchall()}


def get_memory_view(
    db_path: Path,
    *,
    project_id: str | None = None,
    status: str | None = None,
    kind: str | None = None,
    query: str | None = None,
) -> dict:
    db_path = Path(db_path)
    us.ensure_schema(db_path)
    con = us.connect_readonly(db_path)
    try:
        project_names = _project_name_map(con)
        req_clauses = []
        req_args: list = []
        if project_id is not None:
            req_clauses.append("project_id=?")
            req_args.append(project_id)
        if status:
            if status not in STATUSES:
                raise MemoryError("invalid_status", f"未知状态: {status}")
            req_clauses.append("status=?")
            req_args.append(status)
        if kind:
            if kind not in KINDS:
                raise MemoryError("invalid_kind", f"未知需求类型: {kind}")
            req_clauses.append("kind=?")
            req_args.append(kind)
        if query:
            pattern = "%" + str(query).replace("%", "\\%").replace("_", "\\_") + "%"
            req_clauses.append(
                "(content LIKE ? ESCAPE '\\' OR COALESCE(rationale,'') LIKE ? ESCAPE '\\' "
                "OR COALESCE(topic_key,'') LIKE ? ESCAPE '\\')"
            )
            req_args.extend([pattern, pattern, pattern])
        where = (" WHERE " + " AND ".join(req_clauses)) if req_clauses else ""
        req_rows = con.execute(
            f"SELECT * FROM requirements{where} ORDER BY "
            "CASE status WHEN 'active' THEN 0 WHEN 'conflicted' THEN 1 WHEN 'unresolved' THEN 2 "
            "WHEN 'draft' THEN 3 WHEN 'rejected' THEN 4 ELSE 5 END, "
            "COALESCE(updated_at,'') DESC, id",
            tuple(req_args),
        ).fetchall()
        requirements = [_parse_req_row(row, project_names) for row in req_rows]

        dec_clause, dec_args = _project_clause(project_id)
        dec_rows = con.execute(
            f"SELECT * FROM decisions WHERE {dec_clause} "
            "ORDER BY COALESCE(decided_at, created_at, '') ASC, id ASC",
            dec_args,
        ).fetchall()
        decisions = [_parse_decision_row(row, project_names) for row in dec_rows]
        for index, item in enumerate(decisions):
            item["timeline_index"] = index

        task_clause, task_args = _project_clause(project_id)
        task_rows = con.execute(
            f"SELECT * FROM tasks WHERE {task_clause} "
            "ORDER BY COALESCE(created_at,'') ASC, id ASC",
            task_args,
        ).fetchall()
        tasks = [_parse_task_row(row, project_names) for row in task_rows]

        conf_clause, conf_args = _project_clause(project_id)
        conf_rows = con.execute(
            f"SELECT * FROM memory_conflicts WHERE {conf_clause} "
            "ORDER BY CASE status WHEN 'open' THEN 0 ELSE 1 END, COALESCE(updated_at,'') DESC, id",
            conf_args,
        ).fetchall()
        conflicts = [_parse_conflict_row(row, project_names) for row in conf_rows]

        revisions = []
        rev_clause = ""
        rev_args: tuple = ()
        if project_id is not None:
            rev_clause = "WHERE project_id=?"
            rev_args = (project_id,)
        for row in con.execute(
            f"SELECT * FROM memory_revisions {rev_clause} ORDER BY created_at DESC, id DESC LIMIT 100",
            rev_args,
        ).fetchall():
            rev = dict(row)
            rev["detail"] = _loads(rev.get("detail_json"), {})
            rev.pop("detail_json", None)
            revisions.append(rev)

        extractions = []
        ext_clause = ""
        ext_args: tuple = ()
        if project_id is not None:
            ext_clause = "WHERE project_id=?"
            ext_args = (project_id,)
        for row in con.execute(
            f"SELECT * FROM memory_extractions {ext_clause} ORDER BY updated_at DESC, id",
            ext_args,
        ).fetchall():
            ext = dict(row)
            ext["summary"] = _loads(ext.pop("summary_json", "{}"), {})
            ext["limitations"] = _loads(ext.pop("limitations_json", "[]"), [])
            extractions.append(ext)

        projects = []
        for row in con.execute(
            """
            SELECT p.id, p.name, p.root_path,
                   (SELECT COUNT(*) FROM sessions s WHERE s.project_id=p.id) AS session_count,
                   (SELECT COUNT(*) FROM requirements r WHERE r.project_id=p.id) AS requirement_count,
                   (SELECT COUNT(*) FROM decisions d WHERE d.project_id=p.id) AS decision_count
            FROM projects p ORDER BY session_count DESC, p.name COLLATE NOCASE
            """
        ).fetchall():
            projects.append(dict(row))

        counts = _project_counts(con, project_id)
        if project_id is None:
            counts["projects"] = len(projects)
        counts["open_conflicts"] = sum(
            1 for conflict in conflicts if conflict.get("status") == "open"
        )
        counts["total_conflicts"] = len(conflicts)
        counts["revisions"] = len(revisions)
    finally:
        con.close()

    return {
        "schema_version": MEMORY_SCHEMA_VERSION,
        "generated_at": _now(),
        "project_id": project_id,
        "requirements": requirements,
        "decisions": decisions,
        "tasks": tasks,
        "conflicts": conflicts,
        "revisions": revisions,
        "extractions": extractions,
        "projects": projects,
        "counts": counts,
        "statuses": list(STATUSES),
        "status_labels": STATUS_LABELS,
        "kinds": list(KINDS),
        "kind_labels": KIND_LABELS,
        "context_modes": [
            {"id": mode, "label": CONTEXT_MODES[mode], "description": CONTEXT_MODE_DESCRIPTIONS[mode]}
            for mode in ("compact", "standard", "archive")
        ],
    }


# ---------------------------------------------------------------------------
# User review: confirm / edit / reject / resolve conflicts
# ---------------------------------------------------------------------------


def _insert_revision(
    con,
    project_id,
    entity_type: str,
    entity_id: str,
    action: str,
    *,
    old_status=None,
    new_status=None,
    old_content=None,
    new_content=None,
    detail: dict | None = None,
    now: str | None = None,
) -> None:
    now = now or _now()
    rev_id = _id(
        "rev",
        entity_type,
        entity_id,
        action,
        now,
        time.time_ns(),
    )
    con.execute(
        "INSERT INTO memory_revisions "
        "(id, project_id, entity_type, entity_id, action, old_status, new_status, "
        "old_content, new_content, detail_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            rev_id,
            project_id,
            entity_type,
            entity_id,
            action,
            old_status,
            new_status,
            old_content,
            new_content,
            _dumps(detail or {}),
            now,
        ),
    )


def _project_name(con, project_id) -> str:
    if not project_id:
        return ""
    row = con.execute("SELECT name FROM projects WHERE id=?", (project_id,)).fetchone()
    return row[0] if row else ""


def _requirement_view(con, requirement_id: str) -> dict:
    row = con.execute("SELECT * FROM requirements WHERE id=?", (requirement_id,)).fetchone()
    if row is None:
        raise MemoryError("not_found", f"需求不存在: {requirement_id}")
    return _parse_req_row(row, _project_name_map(con))


def _decision_view(con, decision_id: str) -> dict:
    row = con.execute("SELECT * FROM decisions WHERE id=?", (decision_id,)).fetchone()
    if row is None:
        raise MemoryError("not_found", f"决策不存在: {decision_id}")
    return _parse_decision_row(row, _project_name_map(con))


def _open_conflicts_for(con, project_id) -> list[dict]:
    clause, args = _project_clause(project_id)
    rows = con.execute(
        f"SELECT * FROM memory_conflicts WHERE {clause} AND status='open'", args
    ).fetchall()
    return [dict(row) for row in rows]


def _resolve_conflicts_containing(
    con,
    project_id,
    *,
    requirement_id: str | None = None,
    decision_id: str | None = None,
    resolution: str,
    actor: str,
    now: str,
) -> int:
    resolved = 0
    for conflict in _open_conflicts_for(con, project_id):
        req_ids = _loads(conflict.get("requirement_ids_json"), [])
        dec_ids = _loads(conflict.get("decision_ids_json"), [])
        matches = False
        if requirement_id and requirement_id in req_ids:
            matches = True
        if decision_id and decision_id in dec_ids:
            matches = True
        if not matches:
            continue
        conflict_id = conflict["id"]
        con.execute(
            "UPDATE memory_conflicts SET status='resolved', resolution=?, origin='user', updated_at=? WHERE id=?",
            (_clean(resolution), now, conflict_id),
        )
        _insert_revision(
            con,
            conflict.get("project_id"),
            "conflict",
            conflict_id,
            "resolve",
            old_status="open",
            new_status="resolved",
            detail={"resolution": resolution, "actor": actor, "requirement_id": requirement_id, "decision_id": decision_id},
            now=now,
        )
        resolved += 1
    return resolved


def update_requirement(db_path: Path, requirement_id: str, patch: dict, *, actor: str = "user") -> dict:
    if not isinstance(patch, dict):
        raise MemoryError("invalid_patch", "更新内容必须是 JSON 对象")
    allowed = {"content", "status", "rationale", "kind", "topic_key", "superseded_by"}
    unknown = set(patch) - allowed
    if unknown:
        raise MemoryError("invalid_patch", f"不支持的更新字段: {', '.join(sorted(unknown))}")
    db_path = Path(db_path)
    us.ensure_schema(db_path)

    def _apply(con):
        row = con.execute("SELECT * FROM requirements WHERE id=?", (requirement_id,)).fetchone()
        if row is None:
            raise MemoryError("not_found", f"需求不存在: {requirement_id}")
        row = dict(row)
        now = _now()
        old_status = row.get("status") or "draft"
        old_content = row.get("content") or ""
        meta = _loads(row.get("metadata_json"), {})
        new_content = old_content
        if "content" in patch:
            cleaned = _clean(patch.get("content"))
            if not cleaned:
                raise MemoryError("invalid_content", "需求内容不能为空")
            new_content = _truncate(cleaned, dx.MAX_TEXT)
        new_kind = row.get("kind") or "requirement"
        if "kind" in patch:
            if patch["kind"] not in KINDS:
                raise MemoryError("invalid_kind", f"未知需求类型: {patch.get('kind')}")
            new_kind = patch["kind"]
        new_status = old_status
        if "status" in patch:
            if patch["status"] not in STATUSES:
                raise MemoryError("invalid_status", f"未知状态: {patch.get('status')}")
            new_status = patch["status"]
        new_rationale = patch.get("rationale", row.get("rationale"))
        if new_rationale is not None:
            new_rationale = _clean(new_rationale) or None
        new_topic = patch.get("topic_key", row.get("topic_key"))
        confirmed_by = row.get("confirmed_by")
        rejected_by = row.get("rejected_by")
        superseded_by = patch.get("superseded_by", row.get("superseded_by"))

        meta["user_locked"] = True
        meta["reviewed_by"] = actor
        meta["reviewed_at"] = now
        if new_content != old_content:
            meta["edited_by_user"] = True
            meta["edited_at"] = now
        if "topic_key" in patch and new_topic:
            meta["topic_key"] = new_topic

        status_changed = new_status != old_status
        if status_changed or "status" in patch or "superseded_by" in patch:
            if new_status == "active":
                confirmed_by = actor
                rejected_by = None
                superseded_by = None
                meta["confirmed_at"] = now
                meta["last_action"] = "confirmed"
            elif new_status == "rejected":
                rejected_by = actor
                confirmed_by = None
                meta["rejected_at"] = now
                meta["last_action"] = "rejected"
            elif new_status == "draft":
                confirmed_by = None
                rejected_by = None
                meta["last_action"] = "marked_draft"
            elif new_status == "unresolved":
                confirmed_by = None
                rejected_by = None
                meta["last_action"] = "marked_unresolved"
            elif new_status == "conflicted":
                meta["last_action"] = "marked_conflicted"
            elif new_status == "superseded":
                meta["last_action"] = "marked_superseded"

        if new_status == "active" and new_kind == "requirement" and new_topic:
            others = con.execute(
                """
                SELECT * FROM requirements
                WHERE COALESCE(project_id,'')=COALESCE(?, '') AND id != ?
                  AND kind='requirement' AND topic_key=? AND status IN ('active','conflicted')
                """,
                (row.get("project_id"), requirement_id, new_topic),
            ).fetchall()
            for other_row in others:
                other = dict(other_row)
                other_meta = _loads(other.get("metadata_json"), {})
                other_meta["user_locked"] = True
                other_meta["reviewed_by"] = actor
                other_meta["reviewed_at"] = now
                other_meta["last_action"] = "superseded_by_confirm"
                con.execute(
                    "UPDATE requirements SET status='superseded', superseded_by=?, metadata_json=?, updated_at=? WHERE id=?",
                    (requirement_id, _dumps(other_meta), now, other["id"]),
                )
                _insert_revision(
                    con,
                    other.get("project_id"),
                    "requirement",
                    other["id"],
                    "superseded_by_confirm",
                    old_status=other.get("status"),
                    new_status="superseded",
                    old_content=other.get("content"),
                    new_content=other.get("content"),
                    detail={"superseded_by": requirement_id, "actor": actor},
                    now=now,
                )
            _resolve_conflicts_containing(
                con,
                row.get("project_id"),
                requirement_id=requirement_id,
                resolution=f"{actor} 确认 {new_content}",
                actor=actor,
                now=now,
            )

        con.execute(
            """
            UPDATE requirements
            SET content=?, status=?, confirmed_by=?, rationale=?, kind=?, topic_key=?,
                superseded_by=?, rejected_by=?, metadata_json=?, updated_at=?
            WHERE id=?
            """,
            (
                new_content, new_status, confirmed_by, new_rationale, new_kind, new_topic,
                superseded_by, rejected_by, _dumps(meta), now, requirement_id,
            ),
        )
        if status_changed:
            action = {
                "active": "confirm",
                "rejected": "reject",
                "draft": "mark_draft",
                "unresolved": "mark_unresolved",
                "superseded": "mark_superseded",
                "conflicted": "mark_conflicted",
            }.get(new_status, "status_change")
        else:
            action = "edit" if new_content != old_content else "update"
        _insert_revision(
            con,
            row.get("project_id"),
            "requirement",
            requirement_id,
            action,
            old_status=old_status,
            new_status=new_status,
            old_content=old_content,
            new_content=new_content,
            detail={"actor": actor, "patch": patch},
            now=now,
        )
        return _requirement_view(con, requirement_id)

    return us.run_write(db_path, _apply, ensure=False)


def update_decision(db_path: Path, decision_id: str, patch: dict, *, actor: str = "user") -> dict:
    if not isinstance(patch, dict):
        raise MemoryError("invalid_patch", "更新内容必须是 JSON 对象")
    allowed = {"statement", "title", "status", "rationale", "superseded_by"}
    unknown = set(patch) - allowed
    if unknown:
        raise MemoryError("invalid_patch", f"不支持的更新字段: {', '.join(sorted(unknown))}")
    db_path = Path(db_path)
    us.ensure_schema(db_path)

    def _apply(con):
        row = con.execute("SELECT * FROM decisions WHERE id=?", (decision_id,)).fetchone()
        if row is None:
            raise MemoryError("not_found", f"决策不存在: {decision_id}")
        row = dict(row)
        now = _now()
        old_status = row.get("status") or "draft"
        old_statement = row.get("statement") or ""
        meta = _loads(row.get("metadata_json"), {})
        new_statement = old_statement
        if "statement" in patch:
            cleaned = _clean(patch.get("statement"))
            if not cleaned:
                raise MemoryError("invalid_content", "决策内容不能为空")
            new_statement = _truncate(cleaned, dx.MAX_TEXT)
        new_title = row.get("title") or ""
        if "title" in patch:
            new_title = _truncate(_clean(patch.get("title")), 120)
        elif not new_title or new_statement != old_statement:
            if not new_title:
                new_title = _truncate(new_statement, 60)
        new_status = old_status
        if "status" in patch:
            if patch["status"] not in STATUSES:
                raise MemoryError("invalid_status", f"未知状态: {patch.get('status')}")
            new_status = patch["status"]
        new_rationale = patch.get("rationale", row.get("rationale"))
        if new_rationale is not None:
            new_rationale = _clean(new_rationale) or None
        confirmed_by = row.get("confirmed_by")
        rejected_by = row.get("rejected_by")
        superseded_by = patch.get("superseded_by", row.get("superseded_by"))
        decided_at = row.get("decided_at")

        meta["user_locked"] = True
        meta["reviewed_by"] = actor
        meta["reviewed_at"] = now
        if new_statement != old_statement:
            meta["edited_by_user"] = True
            meta["edited_at"] = now

        status_changed = new_status != old_status
        if status_changed or "status" in patch or "superseded_by" in patch:
            if new_status == "active":
                confirmed_by = actor
                rejected_by = None
                superseded_by = None
                decided_at = decided_at or now
                meta["confirmed_at"] = now
                meta["last_action"] = "decided"
            elif new_status == "rejected":
                rejected_by = actor
                confirmed_by = None
                meta["rejected_at"] = now
                meta["last_action"] = "rejected"
            elif new_status == "draft":
                confirmed_by = None
                rejected_by = None
                meta["last_action"] = "marked_draft"
            elif new_status == "unresolved":
                confirmed_by = None
                rejected_by = None
                meta["last_action"] = "marked_unresolved"
            elif new_status == "superseded":
                meta["last_action"] = "marked_superseded"
            elif new_status == "conflicted":
                meta["last_action"] = "marked_conflicted"

        if new_status == "active" and row.get("topic_key"):
            others = con.execute(
                """
                SELECT * FROM decisions
                WHERE COALESCE(project_id,'')=COALESCE(?, '') AND id != ?
                  AND topic_key=? AND status IN ('active','conflicted')
                """,
                (row.get("project_id"), decision_id, row.get("topic_key")),
            ).fetchall()
            for other_row in others:
                other = dict(other_row)
                other_meta = _loads(other.get("metadata_json"), {})
                other_meta["user_locked"] = True
                other_meta["reviewed_by"] = actor
                other_meta["reviewed_at"] = now
                other_meta["last_action"] = "superseded_by_confirm"
                con.execute(
                    "UPDATE decisions SET status='superseded', superseded_by=?, metadata_json=?, updated_at=? WHERE id=?",
                    (decision_id, _dumps(other_meta), now, other["id"]),
                )
                _insert_revision(
                    con,
                    other.get("project_id"),
                    "decision",
                    other["id"],
                    "superseded_by_confirm",
                    old_status=other.get("status"),
                    new_status="superseded",
                    old_content=other.get("statement"),
                    new_content=other.get("statement"),
                    detail={"superseded_by": decision_id, "actor": actor},
                    now=now,
                )
            _resolve_conflicts_containing(
                con,
                row.get("project_id"),
                decision_id=decision_id,
                resolution=f"{actor} 确认决策 {new_statement}",
                actor=actor,
                now=now,
            )

        con.execute(
            """
            UPDATE decisions
            SET title=?, statement=?, status=?, confirmed_by=?, rationale=?, decided_at=?,
                superseded_by=?, rejected_by=?, metadata_json=?, updated_at=?
            WHERE id=?
            """,
            (
                new_title, new_statement, new_status, confirmed_by, new_rationale, decided_at,
                superseded_by, rejected_by, _dumps(meta), now, decision_id,
            ),
        )
        if status_changed:
            action = {
                "active": "confirm",
                "rejected": "reject",
                "draft": "mark_draft",
                "unresolved": "mark_unresolved",
                "superseded": "mark_superseded",
                "conflicted": "mark_conflicted",
            }.get(new_status, "status_change")
        else:
            action = "edit" if new_statement != old_statement else "update"
        _insert_revision(
            con,
            row.get("project_id"),
            "decision",
            decision_id,
            action,
            old_status=old_status,
            new_status=new_status,
            old_content=old_statement,
            new_content=new_statement,
            detail={"actor": actor, "patch": patch},
            now=now,
        )
        return _decision_view(con, decision_id)

    return us.run_write(db_path, _apply, ensure=False)


def update_task(db_path: Path, task_id: str, patch: dict, *, actor: str = "user") -> dict:
    if not isinstance(patch, dict):
        raise MemoryError("invalid_patch", "更新内容必须是 JSON 对象")
    allowed = {"title", "status"}
    unknown = set(patch) - allowed
    if unknown:
        raise MemoryError("invalid_patch", f"不支持的更新字段: {', '.join(sorted(unknown))}")
    db_path = Path(db_path)
    us.ensure_schema(db_path)

    def _apply(con):
        row = con.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            raise MemoryError("not_found", f"任务不存在: {task_id}")
        row = dict(row)
        now = _now()
        old_status = row.get("status") or "draft"
        old_title = row.get("title") or ""
        detail = _loads(row.get("detail_json"), {})
        new_title = old_title
        if "title" in patch:
            cleaned = _clean(patch.get("title"))
            if not cleaned:
                raise MemoryError("invalid_content", "任务标题不能为空")
            new_title = _truncate(cleaned, dx.MAX_TEXT)
        new_status = old_status
        if "status" in patch:
            if patch["status"] not in STATUSES:
                raise MemoryError("invalid_status", f"未知状态: {patch.get('status')}")
            new_status = patch["status"]
        meta = detail.get("metadata") if isinstance(detail.get("metadata"), dict) else {}
        meta["user_locked"] = True
        meta["reviewed_by"] = actor
        meta["reviewed_at"] = now
        detail["metadata"] = meta
        con.execute(
            """
            UPDATE tasks SET title=?, status=?, detail_json=?, origin='user', updated_at=? WHERE id=?
            """,
            (new_title, new_status, _dumps(detail), now, task_id),
        )
        _insert_revision(
            con,
            row.get("project_id"),
            "task",
            task_id,
            "edit" if new_title != old_title else "status_change",
            old_status=old_status,
            new_status=new_status,
            old_content=old_title,
            new_content=new_title,
            detail={"actor": actor, "patch": patch},
            now=now,
        )
        updated = con.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        return _parse_task_row(updated, _project_name_map(con))

    return us.run_write(db_path, _apply, ensure=False)


def resolve_conflict(
    db_path: Path,
    conflict_id: str,
    *,
    chosen_id: str | None = None,
    resolution: str | None = None,
    note: str | None = None,
    actor: str = "user",
) -> dict:
    db_path = Path(db_path)
    us.ensure_schema(db_path)
    resolution = (resolution or "").strip().lower()

    def _apply(con):
        row = con.execute("SELECT * FROM memory_conflicts WHERE id=?", (conflict_id,)).fetchone()
        if row is None:
            raise MemoryError("not_found", f"冲突不存在: {conflict_id}")
        row = dict(row)
        if row.get("status") != "open":
            raise MemoryError("conflict_not_open", "该冲突已经处理")
        now = _now()
        req_ids = _loads(row.get("requirement_ids_json"), [])
        dec_ids = _loads(row.get("decision_ids_json"), [])
        resolution_text = _clean(note) if note else ""

        def _lock_requirement(req_id: str, new_status: str, *, confirmed_by=None, rejected_by=None, superseded_by=None):
            item_row = con.execute("SELECT * FROM requirements WHERE id=?", (req_id,)).fetchone()
            if item_row is None:
                return
            item = dict(item_row)
            meta = _loads(item.get("metadata_json"), {})
            meta["user_locked"] = True
            meta["reviewed_by"] = actor
            meta["reviewed_at"] = now
            meta["last_action"] = f"conflict_{new_status}"
            con.execute(
                """
                UPDATE requirements
                SET status=?, confirmed_by=?, rejected_by=?, superseded_by=?, metadata_json=?, updated_at=?
                WHERE id=?
                """,
                (
                    new_status,
                    confirmed_by if confirmed_by is not None else item.get("confirmed_by"),
                    rejected_by if rejected_by is not None else item.get("rejected_by"),
                    superseded_by if superseded_by is not None else item.get("superseded_by"),
                    _dumps(meta),
                    now,
                    req_id,
                ),
            )
            _insert_revision(
                con,
                item.get("project_id"),
                "requirement",
                req_id,
                f"conflict_{new_status}",
                old_status=item.get("status"),
                new_status=new_status,
                old_content=item.get("content"),
                new_content=item.get("content"),
                detail={"conflict_id": conflict_id, "actor": actor},
                now=now,
            )

        def _lock_decision(dec_id: str, new_status: str, *, confirmed_by=None, rejected_by=None, superseded_by=None):
            item_row = con.execute("SELECT * FROM decisions WHERE id=?", (dec_id,)).fetchone()
            if item_row is None:
                return
            item = dict(item_row)
            meta = _loads(item.get("metadata_json"), {})
            meta["user_locked"] = True
            meta["reviewed_by"] = actor
            meta["reviewed_at"] = now
            meta["last_action"] = f"conflict_{new_status}"
            decided_at = item.get("decided_at") or (now if new_status == "active" else None)
            con.execute(
                """
                UPDATE decisions
                SET status=?, confirmed_by=?, rejected_by=?, superseded_by=?, decided_at=?,
                    metadata_json=?, updated_at=?
                WHERE id=?
                """,
                (
                    new_status,
                    confirmed_by if confirmed_by is not None else item.get("confirmed_by"),
                    rejected_by if rejected_by is not None else item.get("rejected_by"),
                    superseded_by if superseded_by is not None else item.get("superseded_by"),
                    decided_at,
                    _dumps(meta),
                    now,
                    dec_id,
                ),
            )
            _insert_revision(
                con,
                item.get("project_id"),
                "decision",
                dec_id,
                f"conflict_{new_status}",
                old_status=item.get("status"),
                new_status=new_status,
                old_content=item.get("statement"),
                new_content=item.get("statement"),
                detail={"conflict_id": conflict_id, "actor": actor},
                now=now,
            )

        if chosen_id:
            if chosen_id in req_ids:
                target_row = con.execute("SELECT * FROM requirements WHERE id=?", (chosen_id,)).fetchone()
                if target_row is None:
                    raise MemoryError("not_found", f"冲突候选项不存在: {chosen_id}")
                target = dict(target_row)
                target_status = "unresolved" if target.get("kind") == "issue" else "active"
                _lock_requirement(
                    chosen_id,
                    target_status,
                    confirmed_by=actor if target_status == "active" else None,
                    rejected_by=None,
                    superseded_by=None,
                )
                for rid in req_ids:
                    if rid != chosen_id:
                        _lock_requirement(
                            rid,
                            "superseded",
                            superseded_by=chosen_id,
                        )
                for did in dec_ids:
                    _lock_decision(did, "superseded", superseded_by=chosen_id)
                resolution_text = resolution_text or f"采用 {chosen_id}"
            elif chosen_id in dec_ids:
                target_row = con.execute("SELECT * FROM decisions WHERE id=?", (chosen_id,)).fetchone()
                if target_row is None:
                    raise MemoryError("not_found", f"冲突候选项不存在: {chosen_id}")
                _lock_decision(chosen_id, "active", confirmed_by=actor, rejected_by=None, superseded_by=None)
                for did in dec_ids:
                    if did != chosen_id:
                        _lock_decision(did, "superseded", superseded_by=chosen_id)
                for rid in req_ids:
                    _lock_requirement(rid, "superseded", superseded_by=chosen_id)
                resolution_text = resolution_text or f"采用 {chosen_id}"
            else:
                raise MemoryError("invalid_chosen", "选择项不属于该冲突")
        elif resolution in ("unresolved", "mark_unresolved", "keep_unresolved"):
            for rid in req_ids:
                _lock_requirement(rid, "unresolved", confirmed_by=None)
            for did in dec_ids:
                _lock_decision(did, "unresolved", confirmed_by=None)
            resolution_text = resolution_text or "标记为未决"
        else:
            raise MemoryError("invalid_resolution", "请选择一个候选项，或将冲突标记为未决")

        con.execute(
            "UPDATE memory_conflicts SET status='resolved', resolution=?, origin='user', updated_at=? WHERE id=?",
            (resolution_text, now, conflict_id),
        )
        _insert_revision(
            con,
            row.get("project_id"),
            "conflict",
            conflict_id,
            "resolve",
            old_status="open",
            new_status="resolved",
            detail={
                "actor": actor,
                "chosen_id": chosen_id,
                "resolution": resolution_text,
            },
            now=now,
        )
        updated = con.execute("SELECT * FROM memory_conflicts WHERE id=?", (conflict_id,)).fetchone()
        parsed = _parse_conflict_row(updated, _project_name_map(con))
        parsed["requirements"] = [
            _parse_req_row(r, _project_name_map(con))
            for r in con.execute(
                f"SELECT * FROM requirements WHERE id IN ({','.join('?' for _ in req_ids)})", tuple(req_ids)
            ).fetchall()
        ] if req_ids else []
        parsed["decisions"] = [
            _parse_decision_row(r, _project_name_map(con))
            for r in con.execute(
                f"SELECT * FROM decisions WHERE id IN ({','.join('?' for _ in dec_ids)})", tuple(dec_ids)
            ).fetchall()
        ] if dec_ids else []
        return parsed

    return us.run_write(db_path, _apply, ensure=False)


def detect_conflicts(db_path: Path, project_id: str | None = None) -> dict:
    """Re-check stored memory for conflicting current items (manual/API trigger)."""
    db_path = Path(db_path)
    view = get_memory_view(db_path, project_id=project_id)
    created = []
    for item in view["requirements"]:
        if item.get("status") != "active":
            continue
        peers = [
            other
            for other in view["requirements"]
            if other.get("id") != item.get("id")
            and other.get("status") == "active"
            and other.get("kind") == "requirement"
            and item.get("kind") == "requirement"
            and other.get("topic_key") == item.get("topic_key")
            and ((other.get("metadata") or {}).get("value_key") != (item.get("metadata") or {}).get("value_key"))
        ]
        if not peers:
            continue
        for other in peers:
            pair = sorted([item["id"], other["id"]])
            cid = _id("conf", _project_key(item.get("project_id")), "value_conflict", item.get("topic_key") or "", *pair)
            if any(conflict.get("id") == cid for conflict in view["conflicts"]):
                continue
            created.append(
                {
                    "conflict_id": cid,
                    "project_id": item.get("project_id"),
                    "requirement_ids": pair,
                    "summary": f"主题「{(item.get('metadata') or {}).get('topic_text') or item.get('topic_key')}」存在多个当前有效需求",
                }
            )
    if created:
        def _apply(con):
            now = _now()
            for entry in created:
                con.execute(
                    "INSERT OR IGNORE INTO memory_conflicts "
                    "(id, project_id, kind, topic_key, summary, status, severity, "
                    "requirement_ids_json, decision_ids_json, evidence_json, resolution, origin, created_at, updated_at) "
                    "VALUES (?, ?, 'value_conflict', '', ?, 'open', 'warning', ?, '[]', '[]', NULL, 'extracted', ?, ?)",
                    (
                        entry["conflict_id"],
                        entry["project_id"],
                        entry["summary"],
                        _dumps(entry["requirement_ids"]),
                        now,
                        now,
                    ),
                )
        us.run_write(db_path, _apply, ensure=False)
    return {"created": len(created), "conflicts": created, "project_id": project_id}


# ---------------------------------------------------------------------------
# Context length management (compact / standard / archive)
# ---------------------------------------------------------------------------


_CJK_CHAR_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af\uf900-\ufaff]")
_WHITESPACE_RE = re.compile(r"\s+")


def token_estimation(text: str) -> dict:
    text = text or ""
    # C-level regex counting keeps large-session context building linear and fast.
    cjk = len(_CJK_CHAR_RE.findall(text))
    non_ws = len(_WHITESPACE_RE.sub("", text))
    other = non_ws - cjk
    tokens = cjk + math.ceil(other / 4) if (cjk or other) else 0
    if text and tokens == 0:
        tokens = 1
    return {
        "estimated_tokens": tokens,
        "cjk_chars": cjk,
        "other_chars": other,
        "chars": len(text),
        "method": TOKEN_ESTIMATE_METHOD,
        "description": TOKEN_ESTIMATE_DESCRIPTION,
    }


def estimate_tokens(text: str) -> int:
    return token_estimation(text)["estimated_tokens"]


def _load_context_messages(con, project_id=None, session_ids: list[str] | None = None, message_limit=None) -> tuple[list[dict], list[dict], int]:
    sessions = _load_sessions(con, project_id=project_id, session_ids=session_ids, message_limit=message_limit)
    session_summaries = []
    messages = []
    total_messages = 0
    for session in sessions:
        total_messages += int(session.get("message_count", len(session.get("messages") or [])))
        session_summaries.append(
            {
                "id": session.get("id"),
                "source": session.get("source"),
                "source_session_id": session.get("source_session_id"),
                "project_id": session.get("project_id"),
                "title": session.get("title") or "",
                "created_at": session.get("created_at"),
                "message_count": int(session.get("message_count", len(session.get("messages") or []))),
            }
        )
        for message in session.get("messages") or []:
            messages.append(
                {
                    "message_id": message.get("id"),
                    "session_id": session.get("id"),
                    "session_title": session.get("title") or "",
                    "source": session.get("source") or message.get("source") or "",
                    "source_session_id": session.get("source_session_id") or "",
                    "seq": message.get("seq"),
                    "role": message.get("role") or "",
                    "content": message.get("content") or "",
                    "timestamp": message.get("timestamp"),
                }
            )
    return session_summaries, messages, total_messages


def _short_quote(item: dict, limit: int = 120) -> str:
    evidence = item.get("evidence") or []
    if not evidence:
        return ""
    first = evidence[0]
    quote = _clean(first.get("quote") or "")
    return _truncate(quote, limit)


def _role_label(role: str) -> str:
    return {"user": "用户", "assistant": "助手", "system": "系统"}.get(role, role or "消息")


def _render_context_sections(
    mode: str,
    project_label: str,
    project_id,
    sessions: list[dict],
    all_message_count: int,
    requirements: list[dict],
    decisions: list[dict],
    tasks: list[dict],
    conflicts: list[dict],
    messages: list[dict],
    notes: list[str],
) -> tuple[str, list[dict], list[str]]:
    lines_header = [
        f"# AgentTransfer 上下文（{CONTEXT_MODES[mode]}）",
        f"- 项目：{project_label}",
        f"- 项目 ID：{project_id or '未指定（全部项目）'}",
        f"- 会话数：{len(sessions)}，原始消息总数：{all_message_count}",
        f"- 模式说明：{CONTEXT_MODE_DESCRIPTIONS[mode]}",
    ]
    sections: list[tuple[str, str, list[str]]] = []
    sections.append(("summary", "项目摘要", lines_header))

    if mode == "compact":
        next_lines = []
        for conflict in conflicts:
            if conflict.get("status") == "open":
                next_lines.append(f"- [存在冲突] {conflict.get('summary') or ''}")
        for req in requirements:
            if req.get("status") == "unresolved":
                next_lines.append(f"- [待解决] {req.get('content')}")
        if not next_lines:
            next_lines = ["- 暂无未决问题，按当前关键需求继续执行。"]
        sections.append(("next_steps", "下一步", next_lines))

        memory_lines = []
        for req in requirements:
            if req.get("status") in ("active", "conflicted", "unresolved"):
                prefix = f"- [{req.get('status_label') or req.get('status')}][{req.get('kind_label') or req.get('kind')}]"
                line = f"{prefix} {req.get('content')}"
                quote = _short_quote(req)
                if quote:
                    line += f"（依据：{quote}）"
                memory_lines.append(line)
        if not memory_lines:
            memory_lines = ["- 暂无当前有效的关键需求或约束。"]
        sections.append(("requirements", "关键需求与约束", memory_lines))

        decision_lines = []
        for dec in decisions:
            if dec.get("status") in ("active", "conflicted", "unresolved"):
                line = f"- [{dec.get('status_label')}][{dec.get('title') or '决策'}] {dec.get('statement')}"
                if dec.get("rationale"):
                    line += f"（理由：{dec.get('rationale')}）"
                quote = _short_quote(dec)
                if quote:
                    line += f"（依据：{quote}）"
                decision_lines.append(line)
        if decision_lines:
            sections.append(("decisions", "开发决策", decision_lines))

        task_lines = []
        for task in tasks:
            if task.get("task_kind") in ("current", "next"):
                task_lines.append(f"- [{task.get('task_kind')}] {task.get('title')}")
        if task_lines:
            sections.append(("tasks", "当前任务与下一步", task_lines[:10]))
    elif mode == "standard":
        req_lines = []
        for req in requirements:
            prefix = f"- [{req.get('status_label') or req.get('status')}][{req.get('kind_label') or req.get('kind')}]"
            line = f"{prefix} {req.get('content')}"
            quote = _short_quote(req, 160)
            if quote:
                line += f"（依据：{quote}）"
            req_lines.append(line)
        if not req_lines:
            req_lines = ["- 暂无开发记忆，尚未提取或尚无匹配规则。"]
        sections.append(("requirements", "开发记忆（需求、约束与未决问题）", req_lines))

        decision_lines = []
        for dec in decisions:
            line = f"- [时间：{dec.get('decided_at') or dec.get('created_at') or '未知'}][{dec.get('status_label')}] {dec.get('statement')}"
            if dec.get("rationale"):
                line += f"（理由：{dec.get('rationale')}）"
            quote = _short_quote(dec, 160)
            if quote:
                line += f"（依据：{quote}）"
            decision_lines.append(line)
        if decision_lines:
            sections.append(("decisions", "决策时间线", decision_lines))

        conflict_lines = []
        for conflict in conflicts:
            conflict_lines.append(f"- [{conflict.get('status')}] {conflict.get('summary')}")
        if conflict_lines:
            sections.append(("conflicts", "冲突与未决事项", conflict_lines))

        task_lines = [f"- [{task.get('task_kind')}] {task.get('title')}" for task in tasks[:20]]
        if task_lines:
            sections.append(("tasks", "任务草稿", task_lines))

        recent_lines = []
        for message in messages:
            stamp = message.get("timestamp") or "未知时间"
            recent_lines.append(
                f"[{_role_label(message.get('role'))} · {stamp} · {message.get('source')}/{message.get('session_title') or message.get('session_id')}] "
                f"{message.get('content')}"
            )
        if recent_lines:
            sections.append(("messages", f"最近对话（{len(recent_lines)} 条）", recent_lines))
    else:  # archive
        req_lines = []
        for req in requirements:
            line = (
                f"- [id={req.get('id')}][{req.get('status_label')}][{req.get('kind_label')}] "
                f"{req.get('content')}"
            )
            if req.get("rationale"):
                line += f"（理由：{req.get('rationale')}）"
            if req.get("superseded_by"):
                line += f"（替代项：{req.get('superseded_by')}）"
            if req.get("rejected_by"):
                line += f"（拒绝者：{req.get('rejected_by')}）"
            req_lines.append(line)
            for ev in req.get("evidence") or []:
                req_lines.append(
                    f"    证据：source={ev.get('source')} session={ev.get('session_id')} "
                    f"message={ev.get('message_id')} seq={ev.get('seq')} role={ev.get('role')} "
                    f"quote={ev.get('quote')}"
                )
        sections.append(("requirements", "完整需求与约束记忆", req_lines or ["- （无）"]))

        dec_lines = []
        for dec in decisions:
            line = (
                f"- [id={dec.get('id')}][时间：{dec.get('decided_at') or dec.get('created_at') or '未知'}]"
                f"[{dec.get('status_label')}] {dec.get('statement')}"
            )
            if dec.get("rationale"):
                line += f"（理由：{dec.get('rationale')}）"
            if dec.get("superseded_by"):
                line += f"（替代项：{dec.get('superseded_by')}）"
            if dec.get("rejected_by"):
                line += f"（拒绝者：{dec.get('rejected_by')}）"
            dec_lines.append(line)
            for ev in dec.get("evidence") or []:
                dec_lines.append(
                    f"    证据：source={ev.get('source')} session={ev.get('session_id')} "
                    f"message={ev.get('message_id')} seq={ev.get('seq')} quote={ev.get('quote')}"
                )
        sections.append(("decisions", "完整决策时间线", dec_lines or ["- （无）"]))

        task_lines = []
        for task in tasks:
            task_lines.append(f"- [id={task.get('id')}][{task.get('task_kind')}][{task.get('status')}] {task.get('title')}")
            for ev in task.get("evidence") or []:
                task_lines.append(
                    f"    证据：source={ev.get('source')} session={ev.get('session_id')} "
                    f"message={ev.get('message_id')} quote={ev.get('quote')}"
                )
        sections.append(("tasks", "完整任务草稿", task_lines or ["- （无）"]))

        conflict_lines = []
        for conflict in conflicts:
            conflict_lines.append(
                f"- [id={conflict.get('id')}][{conflict.get('status')}] {conflict.get('summary')} "
                f"（需求：{conflict.get('requirement_ids')}，决策：{conflict.get('decision_ids')}，处理：{conflict.get('resolution') or '未处理'}）"
            )
        sections.append(("conflicts", "完整冲突记录", conflict_lines or ["- （无）"]))

        archive_lines = []
        for message in messages:
            archive_lines.append(
                f"### [{_role_label(message.get('role'))} · {message.get('timestamp') or '未知时间'}] "
                f"{message.get('source')} / {message.get('session_title') or message.get('session_id')} "
                f"(session={message.get('session_id')}, message={message.get('message_id')}, seq={message.get('seq')})"
            )
            archive_lines.append(message.get("content") or "")
            archive_lines.append("")
        sections.append(("messages", f"完整原文归档（{len(messages)} 条消息）", archive_lines or ["（无消息）"]))

    if notes:
        sections.append(("limits", "截断与预算说明", [f"- {note}" for note in notes]))

    section_reports = []
    full_parts = []
    for key, name, section_lines in sections:
        section_text = "\n".join(section_lines)
        stat = token_estimation(section_text)
        count = 0
        if key == "requirements":
            count = len(requirements)
        elif key == "decisions":
            count = len(decisions)
        elif key == "tasks":
            count = len(tasks)
        elif key == "conflicts":
            count = len(conflicts)
        elif key == "messages":
            count = len(messages)
        elif key == "next_steps":
            count = len(requirements) + sum(1 for c in conflicts if c.get("status") == "open")
        section_reports.append(
            {
                "key": key,
                "name": name,
                "included": True,
                "count": count,
                "chars": stat["chars"],
                "estimated_tokens": stat["estimated_tokens"],
                "notes": [],
            }
        )
        full_parts.append(f"## {name}\n{section_text}")
    return "\n\n".join(full_parts).strip() + "\n", section_reports, [item["key"] for item in section_reports]


def build_context_bundle(
    db_path: Path,
    *,
    mode: str = "standard",
    project_id: str | None = None,
    session_ids: list[str] | None = None,
    max_tokens: int | None = None,
    recent_messages: int = DEFAULT_RECENT_MESSAGES,
) -> dict:
    if mode not in CONTEXT_MODES:
        raise MemoryError("invalid_mode", f"未知上下文模式: {mode}（可选：compact/standard/archive）")
    if max_tokens is not None:
        if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or max_tokens <= 0:
            raise MemoryError("invalid_max_tokens", "max_tokens 必须是正整数或留空")
    if isinstance(recent_messages, bool) or not isinstance(recent_messages, int) or recent_messages < 0:
        raise MemoryError("invalid_recent_messages", "recent_messages 必须是非负整数")
    recent_messages = min(recent_messages, 200)
    db_path = Path(db_path)
    us.ensure_schema(db_path)

    con = us.connect_readonly(db_path)
    try:
        if project_id is None and session_ids:
            placeholders = ",".join("?" for _ in session_ids)
            rows = con.execute(
                f"SELECT DISTINCT project_id FROM sessions WHERE id IN ({placeholders})",
                tuple(session_ids),
            ).fetchall()
            project_values = [row[0] for row in rows]
            if len(project_values) == 1:
                project_id = project_values[0]
        if mode == "archive":
            message_limit = None
        elif mode == "standard":
            message_limit = recent_messages if recent_messages > 0 else 0
        else:
            message_limit = 0
        sessions, all_messages, total_message_count = _load_context_messages(
            con,
            project_id=project_id,
            session_ids=session_ids,
            message_limit=message_limit,
        )
        project_label = "全部项目"
        if project_id:
            project_label = _project_name(con, project_id) or project_id
            if not sessions:
                # project may exist without matching sessions in selected range
                name = _project_name(con, project_id)
                if name:
                    project_label = name
    finally:
        con.close()

    view = get_memory_view(db_path, project_id=project_id)
    requirements_all = view["requirements"]
    decisions_all = view["decisions"]
    tasks_all = view["tasks"]
    conflicts_all = view["conflicts"]

    limitations: list[str] = []
    notes: list[str] = []
    if mode == "compact":
        requirements = [
            req for req in requirements_all
            if req.get("status") in ("active", "conflicted", "unresolved")
        ]
        decisions = [
            dec for dec in decisions_all
            if dec.get("status") in ("active", "conflicted", "unresolved")
        ]
        tasks = [task for task in tasks_all if task.get("task_kind") in ("current", "next")][:10]
        conflicts = [c for c in conflicts_all if c.get("status") == "open"]
        included_messages = []
    elif mode == "standard":
        requirements = [
            req for req in requirements_all
            if req.get("status") in ("active", "draft", "conflicted", "unresolved", "rejected")
        ]
        decisions = [
            dec for dec in decisions_all
            if dec.get("status") in ("active", "draft", "conflicted", "unresolved", "rejected")
        ]
        tasks = list(tasks_all[:20])
        conflicts = [c for c in conflicts_all if c.get("status") == "open"] or conflicts_all[:0]
        # include recent resolved conflicts only if no open ones? keep open conflicts as key
        if not conflicts:
            conflicts = []
        included_messages = all_messages[-recent_messages:] if recent_messages > 0 else []
    else:
        requirements = list(requirements_all)
        decisions = list(decisions_all)
        tasks = list(tasks_all)
        conflicts = list(conflicts_all)
        included_messages = list(all_messages)

    if not total_message_count:
        limitations.append("no_messages_in_scope")
    if not requirements_all and not decisions_all:
        limitations.append("no_memory_items_extracted")

    def _render(selected_messages, notes_now):
        return _render_context_sections(
            mode,
            project_label,
            project_id,
            sessions,
            len(all_messages),
            requirements,
            decisions,
            tasks,
            conflicts,
            selected_messages,
            notes_now,
        )

    truncated = False
    dropped_messages = 0
    dropped_items = 0
    active_messages = list(included_messages)
    active_requirements = list(requirements)
    active_decisions = list(decisions)
    text, section_reports, section_order = _render(active_messages, notes)
    stat = token_estimation(text)

    if max_tokens is not None and mode != "archive":
        if active_messages and stat["estimated_tokens"] > max_tokens:
            # Binary-search the maximum suffix that fits instead of re-rendering
            # once per dropped message (O(log n) renders for large sessions).
            total_candidates = len(active_messages)
            lo, hi = 0, total_candidates
            best = None
            while lo <= hi:
                keep = (lo + hi) // 2
                trial = active_messages[-keep:] if keep > 0 else []
                trial_text, trial_sections, trial_order = _render(trial, notes)
                trial_stat = token_estimation(trial_text)
                if trial_stat["estimated_tokens"] <= max_tokens:
                    best = (keep, trial_text, trial_sections, trial_order, trial_stat)
                    lo = keep + 1
                else:
                    hi = keep - 1
            if best is None:
                empty_text, empty_sections, empty_order = _render([], notes)
                text, section_reports, section_order = empty_text, empty_sections, empty_order
                stat = token_estimation(empty_text)
                active_messages = []
                dropped_messages = total_candidates
            else:
                keep, text, section_reports, section_order, stat = best
                active_messages = active_messages[-keep:] if keep > 0 else []
                dropped_messages = total_candidates - keep
        included_messages = active_messages

        def _drop_optional_once() -> bool:
            nonlocal dropped_items, text, section_reports, section_order, stat
            optional_req = next(
                (item for item in reversed(requirements) if item.get("status") in ("draft", "rejected")),
                None,
            )
            optional_dec = next(
                (item for item in reversed(decisions) if item.get("status") in ("draft", "rejected")),
                None,
            )
            if optional_req is not None:
                requirements.remove(optional_req)
                dropped_items += 1
            elif optional_dec is not None:
                decisions.remove(optional_dec)
                dropped_items += 1
            elif tasks:
                tasks.pop()
                dropped_items += 1
            else:
                return False
            text, section_reports, section_order = _render(active_messages, notes)
            stat = token_estimation(text)
            return True

        while stat["estimated_tokens"] > max_tokens:
            if not _drop_optional_once():
                break
        if dropped_messages or dropped_items:
            truncated = True

            def _budget_note() -> str:
                parts = []
                if dropped_messages:
                    parts.append(f"{dropped_messages} 条早期对话")
                if dropped_items:
                    parts.append(f"{dropped_items} 条待确认/已拒绝记忆项")
                return f"为满足 {max_tokens} token 预算，已省略{'、'.join(parts)}。"

            notes.append(_budget_note())
            text, section_reports, section_order = _render(active_messages, notes)
            stat = token_estimation(text)
            while stat["estimated_tokens"] > max_tokens:
                if not _drop_optional_once():
                    break
                notes[-1] = _budget_note()
                text, section_reports, section_order = _render(active_messages, notes)
                stat = token_estimation(text)
    if max_tokens is not None and mode == "archive" and stat["estimated_tokens"] > max_tokens:
        limitations.append("archive_exceeds_budget_not_truncated")
        notes.append("完整归档不做截断，当前内容超过预算，请调整预算或改用标准/精简模式。")
        text, section_reports, section_order = _render(active_messages, notes)
        stat = token_estimation(text)

    within_budget = None if max_tokens is None else stat["estimated_tokens"] <= max_tokens
    if within_budget is False and mode != "archive":
        limitations.append("active_memory_exceeds_budget")

    return {
        "schema_version": CONTEXT_SCHEMA_VERSION,
        "mode": mode,
        "mode_label": CONTEXT_MODES[mode],
        "mode_description": CONTEXT_MODE_DESCRIPTIONS[mode],
        "generated_at": _now(),
        "project_id": project_id,
        "project_name": project_label,
        "sessions": sessions,
        "memory": {
            "requirements": requirements,
            "decisions": decisions,
            "tasks": tasks[:10] if mode == "compact" else tasks,
            "conflicts": conflicts,
        },
        "messages": included_messages,
        "sections": section_reports,
        "section_order": section_order,
        "text": text,
        "stats": {
            "chars": stat["chars"],
            "estimated_tokens": stat["estimated_tokens"],
            "message_count": len(included_messages),
            "total_message_count": total_message_count,
            "requirement_count": len(requirements),
            "decision_count": len(decisions),
            "task_count": len(tasks),
            "conflict_count": len(conflicts),
            "session_count": len(sessions),
        },
        "estimation": stat,
        "max_tokens": max_tokens,
        "within_budget": within_budget,
        "truncated": truncated,
        "dropped_messages": dropped_messages,
        "dropped_items": dropped_items,
        "recent_messages_limit": recent_messages if mode == "standard" else None,
        "limitations": limitations,
        "notes": notes,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AgentTransfer 开发记忆与证据管理")
    parser.add_argument("--db", default=str(us.default_db_path()), help="统一数据库路径")
    sub = parser.add_subparsers(dest="command", required=True)

    extract_parser = sub.add_parser("extract", help="从统一消息中提取开发记忆")
    extract_parser.add_argument("--project", default=None, help="项目 ID（省略时处理全部项目）")

    show_parser = sub.add_parser("show", help="查看开发记忆")
    show_parser.add_argument("--project", default=None)
    show_parser.add_argument("--json", action="store_true")

    context_parser = sub.add_parser("context", help="生成上下文长度预览")
    context_parser.add_argument("--project", default=None)
    context_parser.add_argument("--mode", default="standard", choices=("compact", "standard", "archive"))
    context_parser.add_argument("--max-tokens", type=int, default=None)
    context_parser.add_argument("--recent", type=int, default=DEFAULT_RECENT_MESSAGES)
    context_parser.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    if args.command == "extract":
        report = extract_memory(Path(args.db), project_id=args.project)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    if args.command == "show":
        view = get_memory_view(Path(args.db), project_id=args.project)
        if args.json:
            print(json.dumps(view, ensure_ascii=False, indent=2))
            return 0
        print(f"需求/约束/未决：{len(view['requirements'])}  决策：{len(view['decisions'])}  任务：{len(view['tasks'])}  冲突：{len(view['conflicts'])}")
        for req in view["requirements"]:
            print(f"[{req['status_label']}][{req['kind_label']}] {req['content']}  (证据 {len(req.get('evidence') or [])})")
        for dec in view["decisions"]:
            print(f"[决策·{dec['status_label']}] {dec['statement']}")
        return 0
    if args.command == "context":
        bundle = build_context_bundle(
            Path(args.db),
            mode=args.mode,
            project_id=args.project,
            max_tokens=args.max_tokens,
            recent_messages=args.recent,
        )
        if args.json:
            print(json.dumps(bundle, ensure_ascii=False, indent=2))
        else:
            print(bundle["text"])
            print(
                f"\n[统计] 模式={bundle['mode_label']} 估算Token={bundle['stats']['estimated_tokens']} "
                f"字符={bundle['stats']['chars']} 消息={bundle['stats']['message_count']}"
            )
            print(f"[估算方式] {bundle['estimation']['description']}")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
