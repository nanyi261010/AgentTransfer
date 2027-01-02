# Agent Passport & Context Plan 开放格式规范（v0 / v1）

本文档定义 **AgentTransfer** 使用的跨工具交接包目录格式（`agentpassport.v0`）与启动上下文预算计划（`agenttransfer.context-plan.v1`），便于其他 AI 编程工具、CLI 或 MCP 客户端独立实现读取、校验或生成交接包。

对应的机器可读 JSON Schema 位于仓库 [`schema/`](../schema/) 目录：
- [`schema/agentpassport.v0.schema.json`](../schema/agentpassport.v0.schema.json)
- [`schema/handoff.v0.schema.json`](../schema/handoff.v0.schema.json)
- [`schema/guard.v0.schema.json`](../schema/guard.v0.schema.json)

---

## 1. 设计目标与硬性不变量

1. **只读可验（Verify Before Trust）**：接收端在未执行包内任何脚本、未修改目标 Git 仓库前，必须能仅凭 `manifest.json` 与 SHA-256 校验整包完整性、来源属性与缺失清单。
2. **显式保真度（Explicit Fidelity, No Silent Fabrication）**：`full_agent_transfer` 恒为 `false`。任何未采集或不可导出的层（如环境变量具体值、宿主系统提示词、TRAE 未记录的工具调用）必须标记为 `missing` / `names_only` / `unavailable`，严禁由模型脑补伪造。
3. **路径与安全边界**：包内所有文件引用一律使用无 `..`、无驱动器盘符的正斜杠相对路径（`relativePath`）；环境变量只允许记录变量名（`names_only`），凭证与私钥必须在落盘前完成确定性脱敏。
4. **轻启动 + 全量可回溯**：启动正文（`AGENTTRANSFER_HANDOFF.md`）受显式 Token 预算（默认 `8,000 tokens`）约束；其余历史归档至 `history/` 分段索引，由新 Agent 按需或通过 MCP 读取。

---

## 2. Agent Passport 目录结构

一个标准的 Agent Passport 目录（或解压后的便携包）包含以下核心条目：

```text
<passport-root>/
├── manifest.json              # 包级清单：版本、创建时间、来源引用、分层保真度、逐文件 SHA-256
├── agent.json                 # 源 Agent 元数据（宿主类型、模型标记、工作目录摘要、策略摘要）
├── session/
│   └── turns.jsonl            # 规范化并脱敏后的会话事件流（每行一条受 Schema 约束的 Turn 记录）
├── drafts/                    # 从会话与规则文件中提取的候选需求、架构决策、待办与风险草稿（可选）
├── runtime/
│   └── env-names.json         # 仅含环境变量名与运行时依赖清单（绝不含变量值）
└── project/                   # 代码现场快照（可选，关联真实代码项目时生成）
    ├── git-baseline.json      # HEAD 提交、分支、远端指纹与状态摘要
    ├── patches/               # staged.patch / unstaged.patch 与未跟踪文件快照（或 git bundle）
    ├── redaction.json         # 脱敏命中类别与计数审计记录
    └── handoff.json           # 结构化任务、硬约束、冻结测试与验收命令（handoff.v0）
```

---

## 3. 分层保真度契约（`fidelity`）

`manifest.json` 中的 `fidelity` 字段向接手者和下游工具精确声明每一层数据的可信状态：

| 字段 | 允许枚举值 | 含义 |
| --- | --- | --- |
| `identity` | `source` \| `source_metadata_only` \| `missing` \| `legacy_unknown` | 会话身份是否源自本机原始会话库可核验记录 |
| `messages` | `full` \| `partial` \| `missing` | 用户与助手可见对话是否完整（如 TRAE Hook 采集或粘贴标记为 `partial`） |
| `tool_calls` | `full` \| `partial` \| `missing` | 工具调用入参与返回结果是否包含（Codex/Claude/Cursor/Antigravity 可读，TRAE Hook 标 `missing`） |
| `runtime_git` | `full` \| `partial` \| `missing` | 是否包含剥离时刻的 Git 基线与未提交工作树补丁/快照 |
| `runtime_env` | `names_only` \| `missing` | 环境变量状态（安全规范强制最高只能为 `names_only`） |
| `system_prompt` | `full` \| `partial` \| `missing` | 宿主系统提示词是否可核验（无原文时必须标 `missing`） |
| `model` | `known` \| `unknown` | 源会话使用的模型标识是否明确可考 |

---

## 4. 统一启动上下文计划（`agenttransfer.context-plan.v1`）

当接手端将 Passport 挂载到具体宿主（TRAE / Claude Code / Cursor / Antigravity / Codex / 通用目录）时，`tools/context_filter.py` 会生成确定性的上下文预算计划：

1. **统一计量公式**：对实际将注入目标宿主的文本载荷估算 Token，并乘以 **1.25 安全系数**（`C = ceil(estimated_tokens * 1.25)`），防止跨分词器误差导致首轮超限。
2. **默认预算档位**：默认 `8,000 tokens`（支持切换 `4,000` 或自定义预算）。必选核心约束若超出预算，计划直接阻断并输出溢出分组、证据坐标与裁剪建议，绝不静默截断硬约束。
3. **单一正文去重**：
   - 工作区根目录只生成一份启动正文 `AGENTTRANSFER_HANDOFF.md`；
   - Claude Code 的 `CLAUDE.md` 仅写入幂等受管短标记段并引用 `@AGENTTRANSFER_HANDOFF.md`；
   - Cursor 的 `.cursor/rules/agenttransfer-handoff.mdc` 仅写入 `alwaysApply: true` 短引导并指向 `AGENTTRANSFER_HANDOFF.md`，同时安全备份合并项目级 `.cursor/mcp.json`；
   - Antigravity 的 `.agents/rules/agenttransfer_handoff.md` 与 `GEMINI.md` 仅写入受管短标记段与 `@[AGENTTRANSFER_HANDOFF.md]` 引用（严守 24KB 单规则上限），并支持安全备份合并 `~/.gemini/config/mcp_config.json`；
   - TRAE 的 `.trae/rules/agenttransfer_handoff.md` 与一次性 `SessionStart` Hook 仅包含短引导、计划指纹与相对路径，避免同一段上下文被重复计费三次。
4. **未加载历史归档（`history/`）**：未被选入首屏预算的历史对话按序切分为 `history/index.json`、`history/README.md` 与 `history/segments/*.md`，供 Agent 按需翻阅或通过 MCP 查询。

---

## 5. Passport MCP 工具契约（`stdio` JSON-RPC 2.0）

`tools/passport_mcp.py` 针对任意有效 Agent Passport 提供以下标准 MCP 工具：

| 工具名 | 读写属性 | 用途 |
| --- | --- | --- |
| `passport_overview` | 只读 | 返回交接包摘要、来源保真度、Git 基线、提取规则与显式缺失清单 |
| `passport_get_context` | 只读 | 按会话、角色、时间、关键字、前后文窗口与返回字节预算分页检索未加载历史 |
| `passport_list_turns` | 只读 | 分页列出 `session/turns.jsonl` 中的对话轮次与工具调用索引 |
| `passport_get_turn` | 只读 | 读取指定轮次的完整原文与关联工具输出 |
| `passport_search` | 只读 | 在会话、草稿与交接材料中执行全文定位并返回证据坐标 |
| `passport_read_file` | 只读 | 在包内相对路径沙箱内安全读取材料文件（默认单次上限 256 KB，拒绝越界路径） |
| `agenttransfer_capture` | 显式新建 | 将当前宿主的阶段性自述与当前 Git 仓库快照写入**全新** Passport 目录（原包保持只读） |
