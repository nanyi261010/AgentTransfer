"""Receiver-facing missing-layer list (S2-3).

The report already carries fidelity, missing fields and warnings, but a receiver
should not have to read those structures to understand what was NOT carried
over. This module turns them into a short, fixed list with one sentence of
impact per layer. It is presentation data only: it never changes the handoff,
the passport or the guard.
"""
from __future__ import annotations

LAYER_ORDER = (
    "identity",
    "conversation",
    "native_session",
    "tool_trace",
    "tool_results",
    "approvals",
    "runtime_git",
    "runtime_env",
    "runtime_live",
    "memory",
    "policy",
    "system_prompt",
    "model",
    "dependencies",
)

LAYER_LABELS = {
    "identity": "Agent 身份",
    "conversation": "会话原文",
    "native_session": "原生会话",
    "tool_trace": "工具调用轨迹",
    "tool_results": "工具结果全文",
    "approvals": "审批记录",
    "runtime_git": "Git 现场",
    "runtime_env": "运行时环境",
    "runtime_live": "进程与终端",
    "memory": "任务与记忆",
    "policy": "规则与守卫",
    "system_prompt": "系统提示词",
    "model": "模型身份",
    "dependencies": "依赖安装态",
}

LAYER_IMPACTS = {
    "identity": "新宿主只会把它当作来源事实，不能保证同一个原生 agent 身份。",
    "conversation": "你看到的是摘录或部分原文；未搬过来的上下文不能当成已交接。",
    "native_session": "不能恢复原聊天窗口；新会话不会自动带上原上下文。",
    "tool_trace": "工具调用只能按已保存的条目核对；缺失的部分不要靠猜测补全。",
    "tool_results": "长输出可能只剩摘要或截断内容；关键结论要回到材料核对。",
    "approvals": "无法还原每一步是谁批准的；高风险操作请重新确认。",
    "runtime_git": "Git 现场只恢复到快照覆盖的部分；未提交/未跟踪改动可能不完整。",
    "runtime_env": "环境变量只保留名字不保留值；机器私有配置需要你自己补。",
    "runtime_live": "接手后需要自己启动终端/服务；不要假设 A 的进程还在。",
    "memory": "未写入的任务、决策和证据不能当成 A 的想法。",
    "policy": "规则原文可能不完整；越界仍会被守卫拦下，但请先读现有规则。",
    "system_prompt": "原系统提示词不可导出；新宿主必然使用自己的 system prompt。",
    "model": "原模型身份未确认；不保证同一模型，行为可能不同。",
    "dependencies": "先装依赖再判断代码；测试红时不要先改代码绕环境问题。",
}

_LAYER_ALIASES = {
    "messages": "conversation",
    "tool_calls": "tool_trace",
    "runtime_processes": "runtime_live",
    "terminal": "runtime_live",
}


def _item(layer: str, status: str, detail: str, impact: str | None = None) -> dict:
    key = _LAYER_ALIASES.get(layer, layer)
    return {
        "layer": key,
        "label": LAYER_LABELS.get(key, layer),
        "status": status,
        "detail": detail,
        "impact": impact or LAYER_IMPACTS.get(key, "这一层不是原样搬过来的，接手前请先核对。"),
    }


def _is_full(status: str) -> bool:
    return str(status or "").lower() in ("full", "known", "verified", "ok")


def _sort(items: list[dict]) -> list[dict]:
    order = {name: index for index, name in enumerate(LAYER_ORDER)}
    unique: list[dict] = []
    seen: set[str] = set()
    for item in items:
        if item["layer"] in seen:
            continue
        seen.add(item["layer"])
        unique.append(item)
    return sorted(unique, key=lambda item: order.get(item["layer"], len(order)))


def _status(value) -> str:
    text = str(value or "").strip()
    return text or "missing"


def _label(value: str) -> str:
    return str(value or "").strip() or "来源未知"


def from_handoff(handoff: dict) -> list[dict]:
    """Missing layers for the legacy bundle/receive flow."""
    handoff = handoff if isinstance(handoff, dict) else {}
    sources = ((handoff.get("source_and_scope") or {}).get("sources") or [])
    selected: list[tuple[dict, dict]] = []
    for source in sources:
        if not isinstance(source, dict):
            continue
        for session in source.get("sessions") or []:
            if isinstance(session, dict) and (session.get("selection") or {}).get("selected"):
                selected.append((source, session))

    items: list[dict] = []
    if not selected:
        items.append(
            _item(
                "conversation",
                "missing",
                "交接包没有选中任何会话消息。",
                "你只能依据任务卡、规则和 Git 现场接手；需要原文时要联系 A。",
            )
        )
    else:
        manual = [
            source
            for source, _session in selected
            if str((source.get("access") or {}).get("method") or "").lower()
            in ("user_excerpt", "manual_paste", "clipboard", "manual")
        ]
        missing_fields: list[str] = []
        truncated = False
        for _source, session in selected:
            completeness = session.get("completeness") or {}
            truncated = truncated or bool(completeness.get("truncated"))
            for field in completeness.get("missing") or []:
                if field not in missing_fields:
                    missing_fields.append(str(field))
        if manual:
            tools = []
            for source in manual:
                tool = _label(source.get("tool"))
                if tool not in tools:
                    tools.append(tool)
            detail = f"{'、'.join(tools)} 没有可用的自动导出，当前内容是用户摘录；角色、消息时间和项目归属未核验。"
            if missing_fields:
                detail += "缺少字段：" + "、".join(missing_fields[:6])
                if len(missing_fields) > 6:
                    detail += " 等"
                detail += "。"
            items.append(
                _item(
                    "conversation",
                    "partial",
                    detail,
                    "你看到的是摘录，不是逐字原文；未摘录的上下文不能当成已交接。",
                )
            )
        elif truncated:
            detail = "选中会话被截断"
            if missing_fields:
                detail += "，缺少字段：" + "、".join(missing_fields[:6])
            items.append(_item("conversation", "partial", detail + "。"))

    trae_selected = any(
        str(source.get("tool") or "") == "TRAE"
        and any(
            isinstance(session, dict) and (session.get("selection") or {}).get("selected")
            for session in source.get("sessions") or []
        )
        for source in sources
        if isinstance(source, dict)
    )
    if trae_selected:
        items.append(
            _item(
                "native_session",
                "unavailable",
                "TRAE 不提供原生会话导出或注入入口；交接包只能保存摘录。",
                "不能恢复原 TRAE 聊天窗口；新会话不会自动带上原上下文。",
            )
        )

    entries = (handoff.get("dependencies") or {}).get("entries") or []
    entries = [entry for entry in entries if isinstance(entry, dict)]
    if entries:
        detail = f"只保存了 {len(entries)} 项依赖声明，没有在接收机验证安装态。"
        hints = [
            " ".join(
                part
                for part in (str(entry.get("name") or "").strip(), str(entry.get("version_hint") or "").strip())
                if part
            )
            for entry in entries
        ]
        hints = [hint for hint in hints if hint]
        if hints:
            detail += "声明：" + "、".join(hints[:6])
            if len(hints) > 6:
                detail += " 等"
            detail += "。"
        items.append(_item("dependencies", "unverified", detail))
    else:
        items.append(
            _item(
                "dependencies",
                "unverified",
                "交接包没有依赖条目；这不等于接收机已经具备运行环境。",
                "首次运行前先确认解释器和测试运行器；测试红时先查环境。",
            )
        )

    items.append(
        _item(
            "runtime_live",
            "missing",
            "进程、终端、打开文件和未保存编辑器状态不会被搬走。",
        )
    )
    return _sort(items)


def _layer_detail(name: str, status: str, layer: dict) -> str:
    source = str(layer.get("source") or "").strip()
    missing = [str(value) for value in (layer.get("missing") or []) if value]
    if name == "conversation":
        if "legacy_handoff" in source:
            detail = f"会话原文为 {status}：来自 handoff 的选中消息摘录，不是原会话导出。"
        elif source == "manual_paste":
            detail = f"会话原文为 {status}：用户粘贴的摘录，归属未核验；不是原生导出。"
        elif source == "mcp_self_report_no_conversation":
            detail = (
                f"会话原文为 {status}：agent 自述采集，没有原会话 turn；"
                "决策分 decided/inferred。"
            )
        else:
            detail = f"会话原文为 {status}；来源：{source or '未记录'}。"
        if missing:
            detail += "缺少：" + "、".join(missing[:6]) + "。"
        return detail
    if name == "runtime_env":
        return (
            f"运行时环境为 {status}；只记录环境变量名，不记录值，"
            "进程、终端、打开文件不可恢复。"
        )
    if name == "runtime_git":
        return f"Git 现场为 {status}；只恢复到快照覆盖的部分。"
    if name == "memory":
        return f"任务与记忆为 {status}；未写入的部分不能当成 A 的想法。"
    if name == "policy":
        return f"规则与守卫为 {status}；缺失的规则原文需要你补齐。"
    if name == "identity":
        return f"Agent 身份为 {status}；只保留来源元数据，拿不到原生身份与目标。"
    if name == "tool_trace":
        unmapped = [str(value) for value in (layer.get("unmapped_item_types") or []) if value]
        detail = f"工具调用轨迹为 {status}；来源：{source or '未记录'}。"
        if unmapped:
            detail += "未映射条目类型：" + "、".join(unmapped[:6]) + "。"
        return detail
    if name == "model":
        return f"模型身份为 {status}；不能保证新宿主使用同一模型。"
    if name == "system_prompt":
        return f"系统提示词为 {status}；原 system prompt 不可导出。"
    return f"{LAYER_LABELS.get(name, name)}状态为 {status}；来源：{source or '未记录'}。"


def from_passport(
    fidelity: dict | None,
    env: dict | None = None,
    handoff: dict | None = None,
) -> list[dict]:
    """Missing layers for Agent Passport attach reports."""
    fidelity = fidelity if isinstance(fidelity, dict) else {}
    items: list[dict] = []
    layers = fidelity.get("layers")
    if isinstance(layers, dict):
        for name in LAYER_ORDER:
            layer = layers.get(name)
            if not isinstance(layer, dict):
                continue
            status = _status(layer.get("status"))
            if _is_full(status):
                continue
            items.append(_item(name, status, _layer_detail(name, status, layer)))
    else:
        flat = (
            ("identity", "identity"),
            ("messages", "conversation"),
            ("tool_calls", "tool_trace"),
            ("runtime_git", "runtime_git"),
            ("runtime_env", "runtime_env"),
            ("system_prompt", "system_prompt"),
            ("model", "model"),
        )
        for key, layer_name in flat:
            status = _status(fidelity.get(key))
            if _is_full(status):
                continue
            items.append(
                _item(
                    layer_name,
                    status,
                    _layer_detail(layer_name, status, {"source": "flat_fidelity"}),
                )
            )

    env = env if isinstance(env, dict) else {}
    if env.get("status") == "missing":
        missing = [str(value) for value in (env.get("missing") or [])]
        detail = "接收机环境自检未通过。"
        if missing:
            detail += "缺少：" + "；".join(missing[:6]) + "。"
        if env.get("repair_command"):
            detail += f"修复命令：{env['repair_command']}。"
        items.append(_item("dependencies", "missing", detail))
    elif env.get("status") == "ok":
        pass
    elif handoff is not None:
        entries = (handoff.get("dependencies") or {}).get("entries") or []
        detail = "没有在接收机验证依赖安装态。"
        if entries:
            detail = f"只保存了 {len(entries)} 项依赖声明，没有在接收机验证安装态。"
        items.append(_item("dependencies", "unverified", detail))
    else:
        items.append(
            _item(
                "dependencies",
                "unverified",
                "没有环境自检结果；不能确认依赖已经安装在接收机上。",
            )
        )

    items.append(
        _item(
            "runtime_live",
            "missing",
            "进程、终端、打开文件和未保存编辑器状态不会被搬走。",
        )
    )
    return _sort(items)
