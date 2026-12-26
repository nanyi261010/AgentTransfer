"""Draft task/decision/rule extraction for Agent Passport.

Everything produced here is a draft. It is written under
``session/extraction/`` and never replaces canonical memory (``memory/task.json``
or ``memory/decisions.json``). Extraction is rule-based, deterministic and
evidence-bound: every item carries at least one rollout line quote.
"""
from __future__ import annotations

import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import passport_common as pc  # noqa: E402

SCHEMA_VERSION = "agentpassport.drafts.v0"
REPORT_SCHEMA_VERSION = "agentpassport.extraction_report.v0"
RULES_VERSION = "draft-rules.v1"
TZ = timezone(timedelta(hours=8))
MAX_TASKS = 20
MAX_DECISIONS = 20
MAX_RULES = 3
MAX_EVIDENCE_QUOTE = 300
MAX_TEXT = 1000
DRAFTS_JSON = "session/extraction/drafts.json"
DRAFTS_MD = "session/extraction/drafts.md"
REPORT_JSON = "session/extraction/extraction-report.json"

TASK_MARKERS = (
    "帮我", "请", "实现", "修复", "检查", "添加", "创建", "更新", "重构",
    "优化", "迁移", "支持", "处理", "分析", "排查", "写", "改", "生成",
    "部署", "测试", "验证", "整理", "总结", "对比", "接入", "替换",
    "implement", "fix", "add ", "create", "update", "refactor", "optimi",
    "migrate", "support", "check", "investigate", "test", "write", "build",
    "review", "remove", "clean",
)
RULE_MARKERS = (
    "以后", "每次", "始终", "一律", "不要", "必须", "禁止", "只能", "不得",
    "always", "never", "must", "do not", "don't", "only", "forbid",
)
DECISION_MARKERS = (
    "决定", "采用", "改为", "改成", "不再", "约定", "方案", "优先", "使用", "选择",
    "不采用", "保留", "替换", "decided", "we will", "will use", "use ",
    "instead of", "switch to", "keep ", "choose", "prefer", "going with",
)
DECIDED_MARKERS = (
    "决定", "采用", "改为", "改成", "不再", "约定", "同意", "批准", "选择",
    "decided", "chose", "going with", "switch to",
)
LIST_ITEM_RE = re.compile(r"^\s*(?:[-*•]|\d+[.、)])\s+(.+?)\s*$")
SKIP_PREFIXES = ("<", "#", "```", "System:", "Developer:", "AGENTS.md")


def now_iso() -> str:
    return datetime.now(TZ).replace(microsecond=0).isoformat()


def _clean(value) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.split()).strip()


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: max(0, limit - 1)] + "…"


def _content_texts(content) -> list[tuple[str, str, str]]:
    values: list[tuple[str, str, str]] = []
    if isinstance(content, str):
        text = _clean(content)
        if text:
            values.append(("text", text, content))
        return values
    if not isinstance(content, list):
        return values
    for block in content:
        if not isinstance(block, dict):
            continue
        block_type = str(block.get("type") or "text")
        if block_type in ("input_text", "output_text", "text", "summary_text"):
            raw = block.get("text")
            text = _clean(raw)
            if text:
                values.append((block_type, text, raw if isinstance(raw, str) else text))
    return values


def iter_messages(records: list[dict], line_numbers: list[int]):
    """Yield user/assistant messages with rollout line evidence."""
    for index, record in enumerate(records):
        if not isinstance(record, dict):
            continue
        line = line_numbers[index] if index < len(line_numbers) else None
        record_type = str(record.get("type") or "")
        payload = record.get("payload")
        if not isinstance(payload, dict):
            continue
        payload_type = str(payload.get("type") or "")
        if record_type == "response_item" and payload_type == "message":
            role = str(payload.get("role") or "")
            if role not in ("user", "assistant"):
                continue
            for block_type, text, raw in _content_texts(payload.get("content")):
                yield {
                    "role": role,
                    "text": text,
                    "raw": raw,
                    "line": line,
                    "record_ordinal": index,
                    "record_type": record_type,
                    "payload_type": payload_type,
                    "block_type": block_type,
                }
        elif record_type == "event_msg" and payload_type in ("user_message", "agent_message"):
            role = "user" if payload_type == "user_message" else "assistant"
            raw = payload.get("message") or payload.get("text")
            text = _clean(raw)
            if text:
                yield {
                    "role": role,
                    "text": text,
                    "raw": raw if isinstance(raw, str) else text,
                    "line": line,
                    "record_ordinal": index,
                    "record_type": record_type,
                    "payload_type": payload_type,
                    "block_type": "event_msg",
                }
        elif record_type == "event_msg" and payload_type == "item_completed":
            item = payload.get("item")
            if not isinstance(item, dict):
                continue
            item_type = str(item.get("type") or "")
            if item_type not in ("UserMessage", "AgentMessage"):
                continue
            role = "user" if item_type == "UserMessage" else "assistant"
            for block_type, text, raw in _content_texts(item.get("content")):
                yield {
                    "role": role,
                    "text": text,
                    "raw": raw,
                    "line": line,
                    "record_ordinal": index,
                    "record_type": record_type,
                    "payload_type": payload_type,
                    "block_type": block_type,
                }


def _skippable(text: str) -> bool:
    if not text or len(text) < 4:
        return True
    if len(text) > 8000:
        return True
    return text.startswith(SKIP_PREFIXES)


def _marker_count(text: str, markers) -> int:
    lowered = text.lower()
    return sum(1 for marker in markers if marker in lowered)


def _sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[。！？!?；;])|\n+|(?<=\.)\s+", text)
    return [_clean(part) for part in parts if _clean(part)]


def _list_items(text: str) -> list[str]:
    """Only explicit list lines; ordinary prose is never split into todos."""
    values = []
    for line in (text or "").splitlines():
        match = LIST_ITEM_RE.match(line)
        if not match:
            continue
        item = _clean(match.group(1))
        if 6 <= len(item) <= 300:
            values.append(item)
    return values


def _evidence(message: dict, quote: str) -> dict:
    return {
        "source": "codex_rollout",
        "line": message.get("line"),
        "record_ordinal": message.get("record_ordinal"),
        "record_type": message.get("record_type"),
        "payload_type": message.get("payload_type"),
        "role": message.get("role"),
        "quote": _truncate(quote, MAX_EVIDENCE_QUOTE),
        "call_id": None,
    }


def _dedupe_key(text: str) -> str:
    return re.sub(r"[\s\u3000，。！？、；：,.!?;:'\"“”‘’()（）\[\]【】]+", "", text.lower())


def extract_drafts(
    records: list[dict],
    line_numbers: list[int],
    *,
    session_id: str | None = None,
    rollout: dict | None = None,
    source_kind: str = "codex",
) -> dict:
    messages = list(iter_messages(records, line_numbers))
    tasks: list[dict] = []
    decisions: list[dict] = []
    rules: list[dict] = []
    seen: dict[str, set[str]] = {"task": set(), "decision": set(), "rule": set()}
    limitations: list[str] = []
    counters = {"task": 0, "decision": 0, "rule": 0}

    def add(
        kind: str,
        text: str,
        message: dict,
        quote: str,
        confidence: str,
        *,
        task_kind: str | None = None,
        decision_status: str | None = None,
        rationale: str | None = None,
    ) -> None:
        text = _clean(text)
        if not text:
            return
        key = _dedupe_key(text)
        if not key or key in seen[kind]:
            return
        bucket = {"task": tasks, "decision": decisions, "rule": rules}[kind]
        seen[kind].add(key)
        counters[kind] += 1
        item = {
            "id": f"draft-{kind}-{counters[kind]:04d}",
            "kind": kind,
            "text": _truncate(text, MAX_TEXT),
            "status": "draft",
            "confidence": confidence,
            "evidence": [_evidence(message, quote or text)],
        }
        if kind == "task":
            item["task_kind"] = task_kind or "current"
        elif kind == "decision":
            item["status"] = decision_status or "proposed"
            if rationale:
                item["rationale"] = _truncate(rationale, MAX_TEXT)
        bucket.append(item)

    for message in messages:
        if message["role"] != "user":
            continue
        text = message["text"]
        if _skippable(text):
            continue
        task_score = _marker_count(text, TASK_MARKERS)
        question = text.rstrip().endswith(("?", "？"))
        rule_score = _marker_count(text, RULE_MARKERS)
        if task_score or (question and len(text) >= 8):
            confidence = "medium" if (task_score or question) else "low"
            add("task", text, message, text, confidence, task_kind="current")
        if rule_score and len(text) <= 800:
            rule_text = text
            for sentence in _sentences(text):
                if _marker_count(sentence, RULE_MARKERS) and 6 <= len(sentence) <= 500:
                    rule_text = sentence
                    break
            add("rule", rule_text, message, rule_text, "high" if rule_score >= 2 else "medium")

    user_tasks = [item for item in tasks if item.get("task_kind") == "current"]
    if user_tasks:
        for item in user_tasks[:-1]:
            item["task_kind"] = "superseded"
            item["confidence"] = "low"
            item["superseded_by"] = user_tasks[-1]["id"]

    last_assistant = next(
        (message for message in reversed(messages) if message["role"] == "assistant"),
        None,
    )
    if last_assistant and not _skippable(last_assistant["text"]):
        for value in _list_items(last_assistant.get("raw") or last_assistant["text"]):
            add(
                "task",
                value,
                last_assistant,
                value,
                "low",
                task_kind="next",
            )

    for message in messages:
        text = message["text"]
        if _skippable(text):
            continue
        for sentence in _sentences(text):
            if not (8 <= len(sentence) <= 500):
                continue
            score = _marker_count(sentence, DECISION_MARKERS)
            if not score:
                continue
            if sentence.rstrip().endswith(("?", "？")) and "决定" not in sentence and "decided" not in sentence.lower():
                continue
            decided = any(marker in sentence.lower() for marker in DECIDED_MARKERS)
            status = "decided" if decided else "proposed"
            confidence = "high" if decided and score >= 2 else ("medium" if decided else "low")
            text_value = sentence
            rationale = None
            for separator in ("因为", "由于", "because"):
                if separator in sentence:
                    head, _, tail = sentence.partition(separator)
                    if head.strip() and tail.strip():
                        text_value = head
                        rationale = tail
                    break
            add(
                "decision",
                text_value,
                message,
                sentence,
                confidence,
                decision_status=status,
                rationale=rationale,
            )

    for kind, bucket, limit in (
        ("task", tasks, MAX_TASKS),
        ("decision", decisions, MAX_DECISIONS),
        ("rule", rules, MAX_RULES),
    ):
        if len(bucket) > limit:
            del bucket[:-limit]
            limitations.append(f"{kind}_limit_reached:{limit}")

    items = tasks + decisions + rules
    summary = {
        "task_candidates": len(tasks),
        "decision_candidates": len(decisions),
        "rule_candidates": len(rules),
        "items": len(items),
        "messages_scanned": len(messages),
    }
    if not messages:
        limitations.append("rollout 中没有可识别的 user/assistant 消息")
    if not items:
        limitations.append("没有达到阈值的候选；不是没有任务，而是规则未命中")
    return {
        "schema_version": SCHEMA_VERSION,
        "rules_version": RULES_VERSION,
        "generated_at": now_iso(),
        "status": "draft",
        "canonical": False,
        "disclaimer": "这些是规则提取的草稿，未确认，不是正式开发记忆；不得自动替代任务/决策。",
        "source": {
            "kind": source_kind,
            "session_id": session_id,
            "rollout": rollout or {},
        },
        "limits": {
            "max_tasks": MAX_TASKS,
            "max_decisions": MAX_DECISIONS,
            "max_rules": MAX_RULES,
            "max_evidence_quote": MAX_EVIDENCE_QUOTE,
        },
        "summary": summary,
        "items": items,
        "limitations": list(dict.fromkeys(limitations)),
    }


def render_markdown(document: dict) -> str:
    summary = document.get("summary") or {}
    lines = [
        "# 草稿：任务 / 决策 / 规则",
        "",
        "> 这些是规则提取的草稿，未确认，不是正式开发记忆。不得自动替代 `memory/task.json` 或 `memory/decisions.json`。",
        "",
        f"- 规则版本：{document.get('rules_version') or '—'}",
        f"- 来源：{document.get('source', {}).get('kind')} / {document.get('source', {}).get('session_id') or '—'}",
        f"- 任务候选：{summary.get('task_candidates', 0)}",
        f"- 决策候选：{summary.get('decision_candidates', 0)}",
        f"- 规则候选：{summary.get('rule_candidates', 0)}",
        "",
    ]
    groups = (("task", "任务候选"), ("decision", "决策候选"), ("rule", "规则候选"))
    for kind, title in groups:
        items = [item for item in document.get("items") or [] if item.get("kind") == kind]
        if not items:
            continue
        lines.extend([f"## {title}", ""])
        for item in items:
            meta = item.get("confidence")
            if item.get("task_kind") and item["task_kind"] != "current":
                meta = f"{meta} · {item['task_kind']}"
            if item.get("status") and item["status"] != "draft":
                meta = f"{meta} · {item['status']}"
            lines.append(f"### {item.get('id')}（{meta}）")
            lines.append("")
            lines.append(item.get("text") or "")
            if item.get("rationale"):
                lines.append(f"- 理由：{item['rationale']}")
            for evidence in item.get("evidence") or []:
                lines.append(
                    f"- 证据：line {evidence.get('line')} · {evidence.get('payload_type') or evidence.get('record_type')} · {evidence.get('role')} · `{evidence.get('quote')}`"
                )
            lines.append("")
    if document.get("limitations"):
        lines.extend(["## 限制", ""])
        lines.extend(f"- {item}" for item in document["limitations"])
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def record_passport_integrity(out: str | Path, *, before: str, after: str) -> dict:
    """Persist the measured Passport tree hashes into the sidecar report."""
    report_json = Path(out) / REPORT_JSON
    report = pc.read_json(report_json)
    unchanged = before == after
    report["passport_unchanged"] = unchanged
    report["passport_hash_before"] = before
    report["passport_hash_after"] = after
    report["canonical_memory_unchanged"] = unchanged
    pc.write_json_atomic(report_json, report)
    return report


def write_drafts(out: str | Path, document: dict) -> dict:
    out = Path(out)
    drafts_json = out / DRAFTS_JSON
    drafts_md = out / DRAFTS_MD
    report_json = out / REPORT_JSON
    pc.write_json_atomic(drafts_json, document)
    drafts_md.parent.mkdir(parents=True, exist_ok=True)
    drafts_md.write_text(render_markdown(document), encoding="utf-8", newline="\n")
    report = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "rules_version": document.get("rules_version") or RULES_VERSION,
        "generated_at": document.get("generated_at"),
        "status": "draft",
        "canonical": False,
        "source": document.get("source"),
        "summary": document.get("summary"),
        "limits": document.get("limits"),
        "limitations": document.get("limitations"),
        "files": [DRAFTS_JSON, DRAFTS_MD, REPORT_JSON],
        "canonical_memory_unchanged": True,
    }
    pc.write_json_atomic(report_json, report)
    return {
        "status": "draft",
        "canonical": False,
        "summary": document.get("summary"),
        "files": list(report["files"]),
        "limitations": document.get("limitations") or [],
        "report": report,
    }


def read_turns(passport: str | Path) -> list[dict]:
    path = Path(passport) / "session" / "turns.jsonl"
    if not path.is_file():
        return []
    turns: list[dict] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            turns.append(value)
    return turns


# ---------------------------------------------------------------------------
# Unified three-source draft extraction (Codex / Claude / TRAE messages)
# ---------------------------------------------------------------------------

MULTI_SCHEMA_VERSION = "agentpassport.drafts.v2"
MULTI_RULES_VERSION = "draft-rules.v2"
UNIFIED_MAX_TASKS = 120
UNIFIED_MAX_DECISIONS = 160
UNIFIED_MAX_RULES = 80
UNIFIED_MAX_SIGNALS = 600

VALUE_RE = re.compile(
    r"(?<![A-Za-z0-9_.])(\d+(?:\.\d+)?)\s*"
    r"(分钟|小时|秒钟|秒|天|周|个月|月|年|次|个|项|条|人|台|元|GB|MB|KB|毫秒|ms|px|pt|%|行|字符|页)"
    r"(?![A-Za-z0-9_])",
    re.I,
)
CHANGE_MARKERS = (
    "需求变更", "变更为", "变更", "调整为", "调整成", "修改为", "修改成",
    "改成", "改为", "换成", "替换为", "不再",
)
SET_MARKERS = (
    "设置为", "设置成", "设为", "默认", "定为", "保持", "必须", "需要",
    "要求", "应该", "应当", "支持", "限制", "校验", "验证", "新增", "增加",
    "删除", "移除", "保留",
)
STRONG_REQUIREMENT_MARKERS = (
    "需求", "要求", "默认", "必须", "禁止", "不允许", "不得", "只能",
    "设置为", "设置成", "设为", "不能超过", "上限", "至少", "最多",
    "阈值", "规则", "约束",
)
REQUIREMENT_MARKERS = CHANGE_MARKERS + STRONG_REQUIREMENT_MARKERS + (
    "需要", "应该", "应当", "接口", "功能", "模块", "页面", "字段",
    "限制", "校验", "实现", "支持", "保持", "新增", "增加", "删除",
    "移除", "不要", "不能",
)
DECISION_STRONG_MARKERS = (
    "决定", "采用", "选择", "改为", "改成", "调整为", "修改为", "不再",
    "约定", "替换", "优先", "建议采用", "建议使用", "建议选择", "建议改为",
    "建议改成", "建议保留", "方案：", "方案:",
)
SUGGESTION_MARKERS = (
    "建议", "推荐", "可以考虑", "可以改为", "可以改成", "可以调整", "建议将",
    "建议把", "建议采用", "建议使用", "方案：", "方案:",
)
REJECTION_MARKERS = (
    "拒绝", "不同意", "不接受", "不采用", "否决", "驳回", "不要这个",
    "不要这样做", "不要", "不行", "不可以", "取消",
)
ACCEPTANCE_MARKERS = (
    "同意", "批准", "确认采用", "采用这个", "采用该", "就按", "按这个",
    "可以按", "可以，按", "就这样", "好的，改",
)
UNRESOLVED_MARKERS = (
    "待定", "未决", "不确定", "尚未决定", "还没决定", "没有决定", "待确认",
    "需要确认", "待讨论", "暂不确定", "未确定", "还不确定", "待决定",
    "尚未确定", "待补充", "需要进一步确认", "尚未明确", "待定夺",
)
TOPIC_HINTS = (
    "默认", "时间", "接口", "功能", "模块", "页面", "字段", "阈值", "规则",
    "方案", "策略", "逻辑", "参数", "配置", "限制", "权限", "格式", "长度",
)
QUESTION_HINTS = ("是否", "要不要", "能否", "能不能", "如何", "怎么", "多少", "哪", "吗", "？", "?")
REMOVABLE_VERBS = tuple(
    sorted(
        set(
            (
                "需求变更", "建议将", "建议把", "建议", "推荐", "可以考虑",
                "可以改成", "可以改为", "可以把", "设置为", "设置成", "设为",
                "改成", "改为", "调整为", "调整成", "修改为", "修改成",
                "换成", "替换为", "变更为", "保持为", "保持", "要求", "需要",
                "必须", "应该", "应当", "禁止", "不允许", "不得", "不能",
                "不要", "只能", "支持", "使用", "采用", "选择", "决定", "约定",
                "定为", "暂定为", "暂时定为", "待定", "未决", "不确定",
                "尚未决定", "还没决定", "没有决定", "待确认", "需要确认",
                "待讨论", "暂不确定", "未确定", "还不确定", "待决定",
                "尚未确定", "待补充", "尚未明确", "需要进一步确认", "是否",
                "多少", "怎么", "如何", "拒绝", "不同意", "不接受", "不采用",
                "否决", "驳回", "取消", "不要这个", "不要这样做", "同意", "批准",
                "就按", "按这个", "采用这个",
            )
        ),
        key=len,
        reverse=True,
    )
)


def _norm_value(match: re.Match) -> str:
    num = match.group(1)
    unit = match.group(2)
    if unit.lower() == "ms":
        unit = "毫秒"
    elif unit.lower() in ("gb", "mb", "kb"):
        unit = unit.upper()
    elif unit == "秒钟":
        unit = "秒"
    return f"{num}{unit}"


def _value_tokens(text: str) -> list[str]:
    values: list[str] = []
    for match in VALUE_RE.finditer(text or ""):
        token = _norm_value(match)
        if token not in values:
            values.append(token)
    return values


def _scheme_tokens(text: str) -> list[str]:
    values: list[str] = []
    for match in re.finditer(r"(?:方案|选项)\s*([A-Za-z0-9一二三四五六七八九十]+)", text or ""):
        token = f"方案{match.group(1)}"
        if token not in values:
            values.append(token)
    return values


def _topic_from_sentence(sentence: str) -> str:
    text = _clean(sentence)
    text = re.sub(r"^(?:需求变更|需求|要求|变更|另外|然后|此外|同时|接下来)[，,：:；;\s]*", "", text)
    text = VALUE_RE.sub(" ", text)
    text = re.sub(
        r"(?:设置为|设置成|设为|改成|改为|调整为|调整成|修改为|修改成|换成|替换为|变更为|保持为|定为|暂定为)"
        r"\s*[A-Za-z0-9_\-./%]+",
        " ",
        text,
    )
    for _ in range(3):
        before = text
        text = re.sub(r"^(?:我们|我|请|麻烦|建议|推荐|可以考虑)[，,：:\s]*", "", text.strip())
        pattern = "|".join(re.escape(verb) for verb in REMOVABLE_VERBS)
        text = re.sub(pattern, " ", text)
        if text == before:
            break
    text = re.sub(r"(?:的)?方案$|了$|吧$|吗$|呢$|啊$", "", text.strip())
    text = re.sub(r"[\s，,。；;：:！!？?、]+", " ", text).strip(" ，,。；;：:！!？?、")
    text = re.sub(r"^(?:的|了|为|是|把|将|对|关于)+", "", text).strip()
    if len(text) < 2 or all(ch in "的了吗呢吧啊为是把将对将关于" for ch in text):
        return ""
    return text


def _rationale_from_sentence(sentence: str) -> tuple[str, str | None]:
    for separator in ("因为", "由于", "理由是", "，理由", ",理由", "because"):
        index = sentence.find(separator)
        if index > 0:
            head = sentence[:index].strip(" ，,。；;")
            tail = sentence[index + len(separator):].strip(" ，,。；;")
            if head and tail:
                return head, tail
    return sentence, None


def _scheme_token(text: str) -> str:
    match = re.search(r"(?:方案|选项)\s*([A-Za-z0-9一二三四五六七八九十]+)", text or "")
    if not match:
        return ""
    return f"{match.group(0).split()[0]}{match.group(1)}" if " " in match.group(0) else match.group(0)


def _decision_topic(text: str) -> str:
    cleaned = _clean(text)
    scheme = _scheme_token(cleaned)
    cleaned = re.sub(r"^(?:我们|我|请|建议|推荐|可以考虑)[，,：:\s]*", "", cleaned)
    cleaned = VALUE_RE.sub(" ", cleaned)
    if scheme:
        cleaned = cleaned.replace(scheme, " ")
    pattern = "|".join(
        re.escape(verb)
        for verb in (
            "决定", "采用", "选择", "改为", "改成", "调整为", "修改为", "使用",
            "约定", "保留", "替换", "优先", "不再", "建议", "推荐", "可以考虑",
            "方案选择", "方案", "选项", "为", "是",
        )
    )
    cleaned = re.sub(pattern, " ", cleaned)
    cleaned = re.sub(r"[\s，,。；;：:！!？?、]+", "", cleaned).strip("的了吗呢吧啊")
    if len(cleaned) >= 2:
        return cleaned[:40]
    if scheme:
        return "方案选择"
    return ""


def _evidence_unified(entry: dict, quote: str) -> dict:
    return {
        "source": entry.get("source") or "",
        "session_id": entry.get("session_id") or "",
        "source_session_id": entry.get("source_session_id") or "",
        "project_id": entry.get("project_id") or "",
        "message_id": entry.get("message_id") or "",
        "seq": entry.get("seq"),
        "role": entry.get("role") or "",
        "quote": _truncate(_clean(quote), MAX_EVIDENCE_QUOTE),
        "timestamp": entry.get("timestamp"),
        "content_hash": entry.get("content_hash") or "",
    }


def iter_unified_messages(sessions: list[dict]):
    """Yield unified DB messages with source/session/message evidence coordinates.

    ``sessions`` is a list of dictionaries, each containing ``id``, ``source``,
    optional ``source_session_id``/``project_id``/``title`` and a ``messages``
    list with unified message rows (``id``, ``seq``, ``role``, ``content``,
    ``timestamp`` ...). Works identically for Codex, Claude and TRAE rows.
    """
    for session_index, session in enumerate(sessions or []):
        if not isinstance(session, dict):
            continue
        session_id = str(session.get("id") or session.get("session_id") or "")
        source = str(session.get("source") or "")
        for message_index, message in enumerate(session.get("messages") or []):
            if not isinstance(message, dict):
                continue
            raw = message.get("content")
            if not isinstance(raw, str):
                raw = "" if raw is None else str(raw)
            text = _clean(raw)
            if not text:
                continue
            role = str(message.get("role") or "")
            if role not in ("user", "assistant"):
                continue
            message_id = str(message.get("id") or message.get("message_id") or "")
            if not message_id:
                message_id = f"{session_id}:seq{message.get('seq', message_index)}"
            yield {
                "source": source,
                "session_id": session_id,
                "source_session_id": str(session.get("source_session_id") or ""),
                "project_id": str(session.get("project_id") or ""),
                "session_title": str(session.get("title") or ""),
                "session_index": session_index,
                "message_index": message_index,
                "message_id": message_id,
                "seq": message.get("seq") if isinstance(message.get("seq"), int) else message_index,
                "role": role,
                "text": text,
                "raw": raw,
                "timestamp": message.get("timestamp"),
                "content_hash": message.get("content_hash") or "",
                "turn_index": message.get("turn_index"),
                "source_message_id": message.get("source_message_id") or "",
            }


def _looks_like_acceptance(sentence: str) -> bool:
    stripped = sentence.strip(" 。！!，,")
    if stripped in ("可以", "好", "好的", "同意", "确认", "批准", "行", "可以。", "好的"):
        return True
    if any(marker in sentence for marker in ACCEPTANCE_MARKERS):
        return True
    if sentence.startswith("可以，") and len(sentence) <= 24:
        return True
    return False


def _has_rejection_intent(text: str) -> bool:
    if any(marker in text for marker in ("拒绝", "不同意", "不接受", "不采用", "否决", "驳回")):
        return True
    if re.search(
        r"(?:不要|不采用|取消|否决|放弃|不做)\s*(?:这个|该|上述|刚才|这种)?\s*"
        r"(?:方案|建议|选项|提案|改动|功能|设置|实现)",
        text,
    ):
        return True
    if re.search(r"(?:^|[，,。；;\s])(?:不行|不可以)(?:$|[，,。；;！!])", text):
        return True
    return False


def _classify_sentence(sentence: str, role: str) -> tuple[str, str] | None:
    """Return (signal_type, kind) or None for a unified sentence."""
    text = sentence.strip()
    if not text:
        return None
    has_value = bool(VALUE_RE.search(text))
    strong_change = any(marker in text for marker in CHANGE_MARKERS)
    has_reject = _has_rejection_intent(text)
    has_unresolved = any(marker in text for marker in UNRESOLVED_MARKERS)
    has_suggestion = any(marker in text for marker in SUGGESTION_MARKERS)
    has_constraint = _marker_count(text, RULE_MARKERS) > 0 or any(
        marker in text for marker in ("不允许", "不得", "禁止", "只能", "必须", "不要", "不能")
    )
    has_requirement = _marker_count(text, REQUIREMENT_MARKERS) > 0 or has_constraint
    question = text.rstrip().endswith(("?", "？")) or any(
        text.startswith(prefix) for prefix in ("是否", "要不要", "能不能", "能否")
    )
    has_topic_hint = any(hint in text for hint in TOPIC_HINTS)

    if role == "assistant":
        if has_reject:
            return None
        if has_unresolved and not question:
            return ("unresolved", "issue")
        if has_suggestion and (has_value or has_requirement or has_topic_hint):
            return ("suggestion", "requirement")
        return None

    # user messages
    if has_reject:
        return ("rejection", "requirement")
    if has_unresolved or question:
        if has_unresolved:
            return ("unresolved", "issue")
        if question and (has_value or has_topic_hint or any(
            marker in text for marker in ("默认", "需求", "要求", "接口", "功能", "方案", "阈值", "时间", "规则")
        )):
            if any(hint in text for hint in QUESTION_HINTS):
                return ("unresolved", "issue")
    has_strong = any(marker in text for marker in STRONG_REQUIREMENT_MARKERS)
    has_action = any(
        marker in text
        for marker in (
            "请", "帮我", "需要", "应该", "应当", "要求", "支持", "限制",
            "校验", "新增", "增加", "删除", "移除", "保留", "实现", "保持",
            "不要", "不能", "禁止", "只能", "必须",
        )
    )
    requirement_like = bool(
        has_strong
        or strong_change
        or has_constraint
        or (has_value and (has_requirement or has_topic_hint))
        or (has_requirement and has_action)
        or (has_requirement and has_value)
    )
    if requirement_like:
        if has_constraint and not has_value and not strong_change and "方案" not in text:
            return ("requirement", "constraint")
        if has_constraint and not has_value and not any(
            marker in text for marker in ("默认", "接口", "功能", "时间", "阈值", "方案")
        ):
            return ("requirement", "constraint")
        return ("requirement_change" if strong_change else "requirement", "requirement")
    if _looks_like_acceptance(text):
        return ("acceptance", "requirement")
    return None


def extract_unified_drafts(sessions: list[dict]) -> dict:
    """Rule-based draft extraction over unified Codex/Claude/TRAE messages.

    Output remains a draft document (``status='draft'``, ``canonical=False``).
    Every signal/candidate carries ``source``, ``session_id``, ``message_id``,
    ``seq``, ``role`` and ``quote`` evidence so it can jump back to the original
    message in any of the three sources.
    """
    entries = list(iter_unified_messages(sessions))
    tasks: list[dict] = []
    decisions: list[dict] = []
    rules: list[dict] = []
    signals: list[dict] = []
    limitations: list[str] = []
    seen_tasks: set[str] = set()
    seen_decisions: set[str] = set()
    seen_rules: set[str] = set()
    counters = {"task": 0, "decision": 0, "rule": 0, "signal": 0}
    source_counts: dict[str, int] = {}

    def add_item(kind: str, text: str, entry: dict, quote: str, confidence: str, **extra) -> dict | None:
        cleaned = _clean(text)
        if not cleaned:
            return None
        key = _dedupe_key(cleaned)
        seen = {"task": seen_tasks, "decision": seen_decisions, "rule": seen_rules}[kind]
        limits = {"task": UNIFIED_MAX_TASKS, "decision": UNIFIED_MAX_DECISIONS, "rule": UNIFIED_MAX_RULES}[kind]
        if not key or key in seen:
            return None
        if len(seen) >= limits:
            marker = f"{kind}_limit_reached"
            if marker not in limitations:
                limitations.append(marker)
            return None
        seen.add(key)
        counters[kind] += 1
        item = {
            "id": f"draft-{kind}-{counters[kind]:04d}",
            "kind": kind,
            "text": _truncate(cleaned, MAX_TEXT),
            "status": "draft",
            "confidence": confidence,
            "source": entry.get("source"),
            "session_id": entry.get("session_id"),
            "message_id": entry.get("message_id"),
            "evidence": [_evidence_unified(entry, quote or cleaned)],
        }
        item.update(extra)
        {"task": tasks, "decision": decisions, "rule": rules}[kind].append(item)
        return item

    def add_signal(
        signal_type: str,
        kind: str,
        sentence: str,
        entry: dict,
        *,
        quote: str | None = None,
        status_hint: str | None = None,
        rationale: str | None = None,
        confidence: str = "medium",
        decision_topic: str | None = None,
        decision_statement: str | None = None,
    ) -> dict | None:
        if len(signals) >= UNIFIED_MAX_SIGNALS:
            if "signal_limit_reached" not in limitations:
                limitations.append("signal_limit_reached")
            return None
        values = list(dict.fromkeys(_value_tokens(sentence) + _scheme_tokens(sentence)))
        value_key = "+".join(values)
        topic = _decision_topic(decision_statement or sentence) if kind == "decision" else _topic_from_sentence(sentence)
        if kind == "decision" and decision_topic is not None:
            topic = decision_topic
        if kind == "issue":
            topic_key = f"req:{_dedupe_key(topic)}" if topic else f"issue:{_dedupe_key(sentence)}"
        elif kind == "constraint" and not topic:
            topic_key = f"constraint:{_dedupe_key(sentence)}"
        else:
            topic_key = f"req:{_dedupe_key(topic)}" if topic else ""
        counters["signal"] += 1
        quote_text = quote or sentence
        signal = {
            "id": f"signal-{counters['signal']:04d}",
            "signal_type": signal_type,
            "kind": kind,
            "text": _truncate(_clean(sentence), MAX_TEXT),
            "statement": _truncate(_clean(decision_statement or sentence), MAX_TEXT),
            "topic_text": _truncate(topic, 120) if topic else "",
            "topic_key": topic_key,
            "value_key": value_key,
            "values": values,
            "status_hint": status_hint,
            "rationale": _truncate(rationale, MAX_TEXT) if rationale else None,
            "confidence": confidence,
            "source": entry.get("source"),
            "session_id": entry.get("session_id"),
            "source_session_id": entry.get("source_session_id"),
            "project_id": entry.get("project_id"),
            "message_id": entry.get("message_id"),
            "seq": entry.get("seq"),
            "role": entry.get("role"),
            "timestamp": entry.get("timestamp"),
            "quote": _truncate(_clean(quote_text), MAX_EVIDENCE_QUOTE),
            "evidence": [_evidence_unified(entry, quote_text)],
            "signal_index": len(signals),
        }
        signals.append(signal)
        return signal

    def emit_user_decision(entry: dict, sentence: str) -> None:
        head, rationale = _rationale_from_sentence(sentence)
        decision_statement = _clean(head)
        if not decision_statement:
            return
        status_hint = "active" if (
            _marker_count(sentence, DECIDED_MARKERS) > 0
            or "决定" in sentence
            or "采用" in sentence
            or "选择" in sentence
            or "约定" in sentence
        ) else "draft"
        topic = _decision_topic(decision_statement)
        add_signal(
            "decision",
            "decision",
            decision_statement,
            entry,
            quote=sentence,
            status_hint=status_hint,
            rationale=rationale,
            confidence="high" if status_hint == "active" else "low",
            decision_topic=topic,
            decision_statement=decision_statement,
        )
        add_item(
            "decision",
            decision_statement,
            entry,
            sentence,
            "high" if status_hint == "active" else "low",
            status="decided" if status_hint == "active" else "proposed",
            rationale=rationale,
        )

    # Session-scoped list-item tasks from the last assistant message.
    last_assistant_by_session: dict[str, dict] = {}
    for entry in entries:
        if entry["role"] == "assistant":
            last_assistant_by_session[entry["session_id"]] = entry

    for entry in entries:
        source = entry["source"] or "unknown"
        source_counts[source] = source_counts.get(source, 0) + 1
        text = entry["text"]
        if _skippable(text):
            continue
        raw_role = entry["role"]
        if raw_role == "user":
            task_score = _marker_count(text, TASK_MARKERS)
            question = text.rstrip().endswith(("?", "？"))
            if task_score or (question and len(text) >= 8):
                add_item(
                    "task",
                    text,
                    entry,
                    text,
                    "medium" if (task_score or question) else "low",
                    task_kind="current",
                )
            rule_score = _marker_count(text, RULE_MARKERS)
            if rule_score and len(text) <= 800:
                rule_text = text
                for sentence in _sentences(text):
                    if _marker_count(sentence, RULE_MARKERS) and 6 <= len(sentence) <= 500:
                        rule_text = sentence
                        break
                add_item("rule", rule_text, entry, rule_text, "high" if rule_score >= 2 else "medium")

        sentences = _sentences(text)
        if isinstance(entry.get("raw"), str) and len(sentences) == 0:
            sentences = [text]
        for sentence in sentences:
            if not (6 <= len(sentence) <= 600):
                continue
            if sentence.startswith(SKIP_PREFIXES):
                continue

            # A sentence can reject a proposal and state a replacement at once.
            if raw_role == "user" and _has_rejection_intent(sentence) and any(
                m in sentence for m in CHANGE_MARKERS
            ):
                positions = [sentence.find(m) for m in CHANGE_MARKERS if m in sentence]
                split_at = min(pos for pos in positions if pos > 0) if positions else -1
                if split_at > 0:
                    reject_part = sentence[:split_at].strip(" ，,。；;")
                    change_part = sentence[split_at:].strip(" ，,。；;")
                    if reject_part:
                        add_signal("rejection", "requirement", reject_part, entry, status_hint="rejected", confidence="high")
                    if change_part:
                        add_signal(
                            "requirement_change",
                            "constraint" if _classify_sentence(change_part, raw_role) == ("requirement", "constraint") else "requirement",
                            change_part,
                            entry,
                            status_hint="active",
                            confidence="high",
                        )
                    continue

            classification = _classify_sentence(sentence, raw_role)
            if classification is None:
                if raw_role == "user" and not sentence.rstrip().endswith(("?", "？")):
                    decision_markers = any(
                        marker in sentence for marker in DECISION_STRONG_MARKERS
                    )
                    if decision_markers and len(sentence) <= 320:
                        emit_user_decision(entry, sentence)
                continue
            signal_type, kind = classification
            if signal_type == "rejection":
                add_signal(signal_type, kind, sentence, entry, status_hint="rejected", confidence="high")
                continue
            if signal_type == "unresolved":
                add_signal(signal_type, "issue", sentence, entry, status_hint="unresolved", confidence="medium")
                continue
            if signal_type == "acceptance":
                add_signal(signal_type, "requirement", sentence, entry, status_hint="active", confidence="medium")
                continue
            if signal_type == "suggestion":
                if (
                    _scheme_tokens(sentence)
                    and not _value_tokens(sentence)
                    and any(marker in sentence for marker in DECISION_STRONG_MARKERS)
                ):
                    continue
                add_signal(
                    signal_type,
                    kind,
                    sentence,
                    entry,
                    status_hint="draft",
                    confidence="low",
                )
                continue

            if raw_role == "user" and (
                _scheme_tokens(sentence)
                and not _value_tokens(sentence)
                and any(marker in sentence for marker in DECISION_STRONG_MARKERS)
            ):
                emit_user_decision(entry, sentence)
                continue

            # Requirement / change / constraint signals from user messages.
            if kind == "constraint":
                add_signal(signal_type, "constraint", sentence, entry, status_hint="active", confidence="high")
                add_item("rule", sentence, entry, sentence, "high")
                continue
            add_signal(signal_type, "requirement", sentence, entry, status_hint="active", confidence="high")

            # Explicit decisions are also emitted into the decision timeline.
            decision_markers = any(marker in sentence for marker in DECISION_STRONG_MARKERS)
            if decision_markers and len(sentence) <= 320 and not sentence.rstrip().endswith(("?", "？")):
                head, rationale = _rationale_from_sentence(sentence)
                decision_statement = _clean(head)
                status_hint = "active" if raw_role == "user" and (
                    _marker_count(sentence, DECIDED_MARKERS) > 0 or "决定" in sentence or "采用" in sentence
                ) else "draft"
                topic = _decision_topic(decision_statement)
                add_signal(
                    "decision",
                    "decision",
                    decision_statement,
                    entry,
                    quote=sentence,
                    status_hint=status_hint,
                    rationale=rationale,
                    confidence="high" if status_hint == "active" else "low",
                    decision_topic=topic,
                    decision_statement=decision_statement,
                )
                add_item(
                    "decision",
                    decision_statement,
                    entry,
                    sentence,
                    "high" if status_hint == "active" else "low",
                    status="decided" if status_hint == "active" else "proposed",
                    rationale=rationale,
                )

    # Assistant decision proposals and unresolved statements are handled per sentence.
    for entry in entries:
        if entry["role"] != "assistant":
            continue
        text = entry["text"]
        if _skippable(text):
            continue
        for sentence in _sentences(text):
            if not (8 <= len(sentence) <= 500):
                continue
            if len(sentence) > 320:
                continue
            if sentence.rstrip().endswith(("?", "？")) and "决定" not in sentence and "decided" not in sentence.lower():
                continue
            decision_verb = any(marker in sentence for marker in DECISION_STRONG_MARKERS)
            if not decision_verb:
                continue
            head, rationale = _rationale_from_sentence(sentence)
            decision_statement = _clean(head)
            if not decision_statement:
                continue
            if any(m in decision_statement for m in ("禁止", "不允许", "不得")) and not any(
                m in decision_statement for m in ("采用", "选择", "方案", "使用")
            ):
                continue
            topic = _decision_topic(decision_statement)
            add_signal(
                "decision",
                "decision",
                decision_statement,
                entry,
                quote=sentence,
                status_hint="draft",
                rationale=rationale,
                confidence="low",
                decision_topic=topic,
                decision_statement=decision_statement,
            )
            add_item(
                "decision",
                decision_statement,
                entry,
                sentence,
                "low",
                status="proposed",
                rationale=rationale,
            )

    for session_id, entry in last_assistant_by_session.items():
        if _skippable(entry["text"]):
            continue
        for value in _list_items(entry.get("raw") or entry["text"]):
            add_item("task", value, entry, value, "low", task_kind="next")

    # Mark earlier user tasks as superseded in the drafts view (legacy semantics).
    user_tasks = [item for item in tasks if item.get("task_kind") == "current"]
    if user_tasks:
        for item in user_tasks[:-1]:
            item["task_kind"] = "superseded"
            item["confidence"] = "low"
            item["superseded_by"] = user_tasks[-1]["id"]

    signal_summary = {
        "requirement": 0,
        "requirement_change": 0,
        "suggestion": 0,
        "rejection": 0,
        "unresolved": 0,
        "acceptance": 0,
        "decision": 0,
    }
    for signal in signals:
        key = signal["signal_type"]
        signal_summary[key] = signal_summary.get(key, 0) + 1

    if not entries:
        limitations.append("no_messages")
    return {
        "schema_version": MULTI_SCHEMA_VERSION,
        "rules_version": MULTI_RULES_VERSION,
        "generated_at": now_iso(),
        "status": "draft",
        "canonical": False,
        "disclaimer": "本地规则提取结果仅为草稿，未经用户确认不会成为强制验收规则或覆盖已确认记忆。",
        "source": {
            "kind": "unified",
            "sources": sorted(source_counts),
            "source_message_counts": source_counts,
            "session_count": len(sessions or []),
            "message_count": len(entries),
            "sessions": [
                {
                    "id": str(session.get("id") or session.get("session_id") or ""),
                    "source": str(session.get("source") or ""),
                    "source_session_id": str(session.get("source_session_id") or ""),
                    "project_id": str(session.get("project_id") or ""),
                    "title": str(session.get("title") or ""),
                    "message_count": len(session.get("messages") or []),
                }
                for session in (sessions or [])
                if isinstance(session, dict)
            ],
        },
        "summary": {
            "messages_scanned": len(entries),
            "sessions_scanned": len(sessions or []),
            "sources": source_counts,
            "task_candidates": len(tasks),
            "decision_candidates": len(decisions),
            "rule_candidates": len(rules),
            "signal_candidates": len(signals),
            "signals": signal_summary,
            "items": len(tasks) + len(decisions) + len(rules),
        },
        "limits": {
            "tasks": UNIFIED_MAX_TASKS,
            "decisions": UNIFIED_MAX_DECISIONS,
            "rules": UNIFIED_MAX_RULES,
            "signals": UNIFIED_MAX_SIGNALS,
        },
        "items": tasks + decisions + rules,
        "signals": signals,
        "limitations": limitations,
    }


# ---------------------------------------------------------------------------
# Read-only rule / decision extraction for inspect summary
# ---------------------------------------------------------------------------

INSPECT_RULES_VERSION = "inspect-rules.v2"
INSPECT_STRONG_RULES = (
    "必须", "不要", "禁止", "不得", "不能", "只能", "不允许", "务必",
    "规则是", "要求：", "要求:", "约定：", "约定:", "补充一个约定", "明确要求",
    "保持不变", "保持原记录", "保持原样", "保持只读", "保持历史", "保持工作区",
    "保持公共", "保持代码风格", "不改", "不做", "不引入", "不新增", "不修改",
    "不删除", "不重写", "不再", "不要改", "不能改", "禁止修改",
    "always", "never", "must not", "do not", "don't", "forbid",
)
INSPECT_DECISION_MARKERS = (
    "决定", "统一采用", "改为", "改成", "技术栈", "方案定为",
    "确定使用", "选择使用", "统一使用", "不再引入",
    "decided", "we will", "switch to", "going with",
)
INSPECT_SKIP_PREFIXES = (
    "我", "好的", "收到", "明白", "对，", "可以", "确认：", "确认 ", "记录为",
    "后续", "最后", "接下来", "请先", "请通读", "很好", "另外，app/storage.py",
    "交接文档和验收口径整理", "验收 Checklist",
)
INSPECT_MAX_RULES = 16
INSPECT_MAX_DECISIONS = 8
INSPECT_SKIP_PHRASES = (
    "我的意思是", "我建议", "我计划", "我会", "我先", "我确认", "我核对",
)


def _inspect_sentences(text: str) -> list[str]:
    """Split conversation text into statements without breaking rule lists on semicolons."""
    parts = re.split(r"[。！？!?\n]+", str(text or ""))
    return [part.strip() for part in parts if part.strip()]


def _inspect_docs(root: Path) -> list[tuple[str, str, int]]:
    """Collect AGENTS.md / CLAUDE.md lines from the passport tree (read-only)."""
    docs: list[tuple[str, str, int]] = []
    candidates = []
    for base in (root, root / "project"):
        for name in ("AGENTS.md", "CLAUDE.md"):
            candidates.append((base / name, name if base == root else f"project/{name}"))
    seen_paths: set[Path] = set()
    for path, label in candidates:
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if resolved in seen_paths or not path.is_file():
            continue
        seen_paths.add(resolved)
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line_no, raw in enumerate(text.splitlines(), 1):
            line = raw.strip()
            if not line or line.startswith(("#", "```", "<!--")):
                continue
            line = re.sub(r"^(?:[-*•]|\d+[.、)])\s+", "", line).strip()
            if 6 <= len(line) <= 300:
                docs.append((label, line, line_no))
    return docs


def extract_rules_and_decisions(root: str | Path) -> dict:
    """Deterministically extract visible rules and decisions for the inspect card.

    Sources are the passport's ``session/turns.jsonl`` and any bundled
    ``AGENTS.md`` / ``CLAUDE.md``. Extraction is read-only: it never modifies
    the passport or canonical memory. Every item keeps its source coordinates.
    """
    root = Path(root)
    rules: list[dict] = []
    decisions: list[dict] = []
    seen: set[str] = set()
    limitations: list[str] = []

    def classify(text: str, role: str) -> str | None:
        stripped = text.strip()
        if not stripped or len(stripped) < 6 or len(stripped) > 320:
            return None
        if stripped.startswith(INSPECT_SKIP_PREFIXES):
            return None
        if any(phrase in stripped for phrase in INSPECT_SKIP_PHRASES):
            return None
        if stripped.endswith(("?", "？", "吗")):
            return None
        lowered = stripped.lower()
        strong_rule = any(marker in lowered for marker in INSPECT_STRONG_RULES)
        decision = any(marker in lowered for marker in INSPECT_DECISION_MARKERS)
        if role == "assistant" and not stripped.startswith(
            ("按之前确认的规则", "按照约定", "按约定", "规则是", "已确认的规则")
        ):
            return None
        if decision and (
            stripped.startswith(("决定", "统一采用"))
            or any(marker in stripped for marker in ("决定", "统一采用", "改为", "改成", "方案定为", "确定使用"))
        ):
            return "decision"
        if strong_rule:
            return "rule"
        if decision:
            return "decision"
        return None

    def add(kind: str, text: str, evidence: dict) -> None:
        key = _dedupe_key(text)
        if not key or key in seen:
            return
        bucket = rules if kind == "rule" else decisions
        limit = INSPECT_MAX_RULES if kind == "rule" else INSPECT_MAX_DECISIONS
        if len(bucket) >= limit:
            return
        seen.add(key)
        bucket.append({
            "id": f"derived-{kind}-{len(bucket) + 1:04d}",
            "kind": kind,
            "text": _truncate(_clean(text), MAX_TEXT),
            "status": "active" if kind == "rule" else "decided",
            "confidence": "high" if evidence.get("source") != "conversation" or evidence.get("role") == "user" else "medium",
            "evidence": [evidence],
        })

    turns_path = root / "session" / "turns.jsonl"
    source_counts = {"conversation": 0, "docs": 0}
    if turns_path.is_file():
        for line_no, raw_line in enumerate(
            turns_path.read_text(encoding="utf-8", errors="replace").splitlines(), 1
        ):
            if not raw_line.strip():
                continue
            try:
                turn = json.loads(raw_line)
            except ValueError:
                continue
            if not isinstance(turn, dict):
                continue
            role = str(turn.get("role") or "")
            if role not in ("user", "assistant"):
                continue
            content = turn.get("content")
            if not isinstance(content, str) or not content.strip():
                continue
            for sentence in _inspect_sentences(content):
                kind = classify(sentence, role)
                if not kind:
                    continue
                evidence = {
                    "source": "conversation",
                    "line": line_no,
                    "turn_id": str(turn.get("turn_id") or ""),
                    "ordinal": turn.get("ordinal"),
                    "role": role,
                    "source_id": str(turn.get("source_id") or turn.get("source") or ""),
                    "session_id": str(turn.get("session_id") or ""),
                    "quote": _truncate(_clean(sentence), MAX_EVIDENCE_QUOTE),
                }
                add(kind, sentence, evidence)
                source_counts["conversation"] += 1
    else:
        limitations.append("没有 session/turns.jsonl，无法从对话提取规则/决策。")

    for label, line, line_no in _inspect_docs(root):
        lowered = line.lower()
        if not any(marker in lowered for marker in INSPECT_STRONG_RULES + INSPECT_DECISION_MARKERS):
            continue
        kind = "decision" if any(m in lowered for m in ("采用", "选择", "技术栈", "方案")) and not any(
            m in lowered for m in ("不要", "禁止", "不得", "必须", "不能", "只能", "不允许", "冻结", "规则是", "要求")
        ) else "rule"
        evidence = {
            "source": label,
            "line": line_no,
            "turn_id": "",
            "ordinal": None,
            "role": "document",
            "source_id": label,
            "session_id": "",
            "quote": _truncate(_clean(line), MAX_EVIDENCE_QUOTE),
        }
        add(kind, line, evidence)
        source_counts["docs"] += 1

    return {
        "schema_version": "agentpassport.inspect_rules.v0",
        "rules_version": INSPECT_RULES_VERSION,
        "ok": True,
        "rules": rules,
        "decisions": decisions,
        "items": rules + decisions,
        "counts": {
            "rule": len(rules),
            "decision": len(decisions),
            "total": len(rules) + len(decisions),
        },
        "source_counts": source_counts,
        "limitations": list(dict.fromkeys(limitations)),
    }
