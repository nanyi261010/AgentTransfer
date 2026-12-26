# AgentTransfer 能力现状与目标差距报告

- 日期：2026-12-06
- 当前版本：0.9.1
- 状态：自动验收通过；A11 异机真人待做；未发布
- 总目标：把正在工作的 agent 从 Codex / TRAE / Claude Code 中剥离为可携带的 Agent Passport，再挂到另一个宿主继续工作；产品对象是 agent，不是项目

## 1. 结论摘要

1. **“工作现场护照”已经可用**：Codex、Claude Code、legacy 三种来源都能 detach；显式对话、任务、工具调用、Git 现场、证据和部分规则可以带走。
2. **“换工作区继续干”已经可用**：可以挂到 TRAE 工作区、Claude Code 工作区、Codex 仓库，或输出 generic 上下文包；但都不是宿主原生聊天会话。
3. **“原生会话接管”基本没有实现**：只有 Codex→Codex 新线程注入这一条实验路径，且不是原 session；TRAE 和 Claude 都没有原生水合入口。
4. **“同一个 agent 无损转移”仍未达成**：身份、逐次审批、运行时进程/打开文件/终端、Claude system prompt、模型内部状态和隐式决策仍然缺失或不可搬运。

## 2. 已实现能力

### 2.1 剥离来源

| 来源 | 能力 | 真实证据 |
| --- | --- | --- |
| Codex | SQLite 线程 + JSONL/`.jsonl.zst` rollout；system prompt、工具结果、Git、证据 | 真实线程 40 turns；`.zst` 14 条记录，base instructions 17,730 字符 |
| Claude Code | JSONL 会话解析、`message.id` 分组、工具配对、逐次审批、sidechain、大结果落盘 | Claude Code 2.1.330 真实会话 7 turns |
| legacy / handoff | `.agenttransfer` / handoff 契约解析 | 真实 legacy 25 turns |

### 2.2 Passport 内容

| 层 | 状态 | 说明 |
| --- | --- | --- |
| identity | 部分 | `agent_id` 新生成；identity_source=metadata_only；不是宿主级身份延续 |
| conversation | 部分到完整 | Codex 可 full/partial；Claude 保留 turns；压缩/截断仍可能丢 |
| tool_trace | 部分到完整 | 调用可保留；大结果落盘或截断；孤儿结果单独标记 |
| tool_results | 部分 | `.zst` 可补 `function_call_output`；真实 Codex 样本没有输出，补回为 0 |
| approvals | 部分/缺失 | Claude 有逐次审批；Codex 只有线程级 approval/sandbox 策略，逐次审批缺失 |
| git_state | 部分到完整 | 工作树、脏层、HEAD 可恢复；中间编辑过程和未保存缓冲区不一定在 |
| dependencies | 部分 | 清单原样快照；未安装、未解析、未验证精确版本 |
| runtime | 缺失 | 进程、打开文件、终端固定 unavailable；环境变量只有名字没有值 |
| system_prompt | 部分/缺失 | Codex base instructions 可 full；Claude 固定 missing；agent 身份/目标/能力仍 partial |
| memory_policy | 部分/缺失 | 依赖 handoff overlay；没有 overlay 时任务/决策/规则为 missing；自动草稿不是 canonical |
| model | 已知/未知 | 只有源和目标模型都已知且一致时 `same_model=true` |

`full_agent_transfer` 始终为 `false`，没有因为 `.zst` 或草稿提取而抬高。

### 2.3 挂载目标

| 目标 | 能力 | 原生会话 |
| --- | --- | --- |
| `generic` | 输出可读上下文包 | 否 |
| `trae_workspace` | 隔离 worktree、Git 现场、材料、Passport MCP、打开工作区 | 否；`native_session=false`、`workspace_only=true` |
| `claude_workspace` | 隔离 worktree、Git 现场、材料、项目 `.mcp.json` 合并/备份/自检 | 否；需在 Claude 内批准 MCP |
| `codex_thread` | 新建 Codex 线程并 `thread/inject_items` 注入历史 | 实验性；不是原 session；回读可能不完整 |
| `claude_session` | 未实现、未加入 `ATTACH_TARGETS` | 否 |

### 2.4 基础设施

- 迁出锁：按来源会话加锁，`O_EXCL`、owner_token、stale 判定、显式强夺归档。
- 状态机：`probing → snapshotting → parsing → verifying → published`，崩溃后对账为 `interrupted`，不产生半成品 Passport。
- 桌面端：来源选择、会话表、真实阶段时间线、中断提示、重试/清理、草稿与证据展示。
- `.zst`：外部 zstd 后端、哈希、权威性判断、压缩/解压/行数/超时上限。
- 草稿提取：任务 `current/next/superseded`、决策 `decided/proposed`、证据行号、置信度、规则版本；不写 canonical memory。
- Passport MCP：stdio JSON-RPC、只读查询 manifest/turns/tools/evidence/runtime 等。
- 守卫与交付：review_gate、guard 证据、0.9.1 源码包/exe、doctor、最终 `verify.py`。

## 3. 支持矩阵

| 来源 \ 目标 | Codex 新线程 | TRAE 工作区 | Claude Code 工作区 | generic |
| --- | --- | --- | --- | --- |
| Codex | 支持（实验，新建线程） | 支持 | 代码路径支持，未真实实测 | 支持 |
| Claude Code | 代码路径支持，未实测 | 支持 | 支持（仅工作区） | 支持 |
| legacy | 代码路径支持，未实测 | 支持 | 代码路径支持，未实测 | 支持 |
| TRAE | 不支持（无法作为来源） | — | — | — |

## 4. 离目标还有多远

按四个层次判断，不用单一百分比掩盖差异：

| 目标层 | 状态 | 还差什么 |
| --- | --- | --- |
| 1. 现场剥离与封装 | 基本可用 | 审批、运行时、Claude prompt、身份层、依赖安装态 |
| 2. 换工作区继续干 | 可用 | 启动引导、环境复核、跨机验证 |
| 3. 宿主原生会话接管 | 原型/空白 | Codex 只有新线程实验；TRAE/Claude 无公开入口 |
| 4. 同一个 agent 无损转移 | 未达成 | 宿主身份连续性、模型内部状态、隐式决策、活现场 |

## 5. 未实现项与原因

| 未实现/未完成项 | 现状 | 原因 | 类型 | 能否继续解 |
| --- | --- | --- | --- | --- |
| TRAE 原生会话创建/导入 | 未实现 | TRAE 无公开会话水合 API；扩展调不到内部接口 | 宿主限制 | 只能等官方 API |
| Claude 原生会话水合 | 未实现 | Claude Code 无公开导入入口；`resume` 行为未验证 | 宿主限制 | 只能等官方 API |
| Codex 原 session 恢复 | 未实现 | 只有实验性新建线程注入，没有 resume/fork 公开路径 | 宿主限制 | 维持实验原型 |
| 跨机 Codex 接管 | 未验证 | A11 未执行；目前只在本机验证 | 工程/验收 | 可做，需异机真人 |
| 身份连续性 | 部分 | `agent_id` 新生成，宿主级身份没有可携带表示 | 宿主 + 工程 | 可加强标识，不能变原生 |
| Claude system prompt | 缺失 | 源内没有可核验的原生来源，不能编造 | 源数据 | 不可补，只能如实 missing |
| Codex 逐次审批 | 缺失 | 源内只有线程级策略，没有逐条 decision | 源数据 | 不可补 |
| 工具结果完整性 | 部分 | 部分会话没有 `function_call_output`；大结果截断；孤儿结果 | 源数据 + 工程 | 可继续提高配对率 |
| 进程/打开文件/终端 | 缺失 | 宿主没有稳定、可携带的表示 | 本质限制 | 基本不可搬运 |
| 依赖安装态 | 部分 | 只快照清单，不安装、不解析 | 工程 | 可做只读复核 |
| 隐式决策/否决方案 | 部分 | 没写进对话的内容无法提取；草稿低置信 | 本质限制 | 只能靠 overlay 补写 |
| 子代理拓扑 | 未验证 | sidechain 记录保留，但拓扑映射未证实 | 工程 | 可继续探测 |
| 模型内部状态 | 未实现 | KV cache/隐式注意力不属于可导出数据 | 本质限制 | 不可搬运 |
| 草稿 canonical 化 | 未做 | 需要用户确认；handoff 必填字段不能编造 | 产品决策 | 可做确认流程 |

## 6. 哪些还能继续做

### P0：受宿主限制，不能靠我们单方面解决

- TRAE 原生会话导入；
- Claude 原生会话水合；
- Codex 原 session resume。

这三项都需要宿主开放接口。没有接口时，逆向和 UI 自动化不做。

### P1：工程上还能提高接手质量

1. TRAE 接手引导器：workspace 启动说明 + `passport_bootstrap` MCP 工具 + 环境复核清单。
2. 身份层加强：明确标注新 agent、来源 agent、模型、能力差异；不冒充原 session。
3. 工具结果配对率：继续处理 `.zst`、孤儿结果、大结果引用。
4. 依赖安装态只读复核：版本、可执行文件、端口、服务。
5. 跨机 A11：另一台机器、未参与开发的人执行。

### P2：产品定位

- 把 TRAE/Claude 定义为“只读接手端”：工作区 + 材料 + MCP + 启动引导。
- 把 Codex 新线程标注为实验性，不承诺原 session 接管。
- 不宣称 `full_agent_transfer`，直到身份、审批、运行时和 prompt 都能达到 full。

## 7. 验收状态

- 0.9.1 自动验收通过：32 项相关测试、65 项扩展回归、`tools/verify.py` 输出 `ALL CHECKS PASSED`。
- 0.9.1 源码包 `956815d8...`，exe `65ae9c5d...`，exe 包 `ebcf1875...`。
- A11 未执行，已生成 `dist/a11/preflight-0.9.1.json` 和 `A11-验收记录-0.9.1.md`；必须由异机、未参与开发的人执行。
- 未发布。

## 8. 一句话

**能把 agent 的工作现场带走，并让新宿主里的新 agent 按需读取、继续干活；但不能把原 agent 的原生会话原样接回去。** 前者已基本交付，后者受宿主接口和本质限制，仍是未完成项。
