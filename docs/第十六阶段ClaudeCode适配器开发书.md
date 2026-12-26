# 第十六阶段 Claude Code 适配器开发书（第一步）

- 阶段：16 / 四步计划中的第一步
- 状态：开发书，未开工
- 目标：Claude Code 作为来源的 `detach`，以及 Claude Code 作为目标的 `attach`
- 本步交付：`claude_workspace` 必达；`claude_session` 原生水合只做探针，探针不过不实现、不宣称
- 本步不做：迁出锁与状态机、桌面应用入口、任务/决策自动提取（后续三步）

## 1. 目标

把 Claude Code 本地会话剥离成标准 Agent Passport，并能挂载回 Claude Code：

```text
Claude Code 会话 --detach--> .passport --attach--> Claude Code 隔离工作区 / 可选原生会话
```

同时自动获得两条已有链路：

- Claude Code → TRAE：复用现有 `trae_workspace` attach
- Claude Code → generic：复用现有 `generic` attach

“挂载”分两级，必须分开宣传：

| 级别 | 行为 | 声明 |
| --- | --- | --- |
| L1 `claude_workspace` | 隔离 worktree + Git 现场 + materials + 项目级 MCP 查询 | `native_session=false`、`workspace_only=true` |
| L2 `claude_session` | 向 Claude Code 注入历史并让它 `--resume` 同一会话 | 只有 S4 探针全部通过才允许实现和声明 |

L2 未通过时，`ATTACH_TARGETS` 中不得出现 `claude_session`，避免把“新 agent 读材料”说成“原会话接管”。

## 2. 硬约束

1. 源码只读：detach 不写 `~/.claude`、不写源仓库、不改源会话文件。
2. 不猜字段：S0 没证实的路径、记录类型、字段名、状态值，一律不得进入代码常量。
3. 不伪造：没有原生 system prompt 就写 `missing`；没有逐次审批就写 `approvals: missing`；没有原生 agent 身份就写 `identity_source: generated`。
4. 不静默降级：布局或版本不支持时返回 `source_unavailable`，不得退回 legacy、不得扫描磁盘找“看起来像会话”的文件。
5. 不重放工具、不执行终端命令、不打开 Claude UI。
6. 自动测试不调用真实模型、不使用真实凭证；L2 真人探针必须由用户显式执行。
7. 不修改冻结测试、不运行 A11、不运行最终 `verify.py`、不发布。
8. 不引入第三方依赖。
9. **本步新增代码不得读取 Codex `.zst` rollout**；那是后续第三步的独立范围。

## 3. 为什么必须先做 S0 探针

Claude Code 的本地存储、会话记录形态、工具调用配对方式、子代理表示、审批记录位置、`--resume` 行为都可能随版本变化。开发书不把任何一项当成已知事实。

S0 的产出是“支持矩阵 + 字段证据”，不是“能跑就行”。S0 未确认的项，后续代码只能按 `missing/unavailable` 处理。

### 3.1 探针输入

```text
passport.py probe --source claude
  [--claude-home <dir>]        # 默认取 CLAUDE_CONFIG_DIR 或用户目录下的 .claude
  [--session <id>]             # 可选：查看单个会话
  [--json]
```

只读操作：

- 定位 Claude Code CLI（`claude` / `claude.exe`）并记录 `--version` 结果，找不到 CLI 不视为失败。
- 枚举本机会话文件，统计数量、大小、sha256。
- 对指定会话做结构统计，不输出完整正文。

### 3.2 探针必须回答的问题

| 编号 | 待确认项 | 通过标准 | 未通过时的行为 |
| --- | --- | --- | --- |
| Q1 | 本地会话根目录与项目分组规则 | 能从 `--claude-home` 定位到至少一个可解析会话 | `source_unavailable` |
| Q2 | 会话文件格式 | 逐行解析成功率 100%，未知行类型有计数 | 未知类型不映射，计入 limitations |
| Q3 | 会话 ID 与标题 | 能稳定取得会话 ID；标题有则记录，无则标 generated | 不生成假标题来源 |
| Q4 | 用户/助手消息 | 能区分角色并取得时间、正文 | 该会话 conversation=partial 或 missing |
| Q5 | 工具调用与结果 | 能按调用 ID 配对；未配对有计数 | 未配对结果只进 orphan 证据，不补 call_id |
| Q6 | 子代理/侧链 | 能识别并保留拓扑；不能识别则明确 `subagents: unavailable` | 主会话仍可剥离，conversation 标 partial |
| Q7 | system prompt | 会话内有可核验的 system 记录才写 full | 写 `missing`，不从文档或记忆重建 |
| Q8 | 审批记录 | 存在逐次 decision 字段才写 approvals | 只记录线程/项目级权限模式，标 missing/partial |
| Q9 | 模型名 | 所有助手消息一致才写 known；混合模型标 partial/missing | 不取“最后一条”冒充 |
| Q10 | 压缩/摘要记录 | 能识别上下文压缩产物并标 partial | 不把摘要当原始消息 |
| Q11 | `--resume` 与 `--print`/输出格式 | 帮助信息与实际行为一致，能脚本化验证 | L2 不实现 |
| Q12 | 项目级 MCP 配置面 | 能确认 `.mcp.json` 或等价入口确实被当前版本读取 | 退回 materials-only，标 `mcp_unverified` |

### 3.3 探针输出

写入临时证据目录，不写 Passport：

```text
claude-probe/
  probe.json          # 版本、路径、支持矩阵、计数、限制
  sessions.json       # 会话索引：id、路径、大小、sha256、mtime
  session-<id>.json   # 单会话结构统计（不含正文）
```

`probe.json` 至少包含：

```json
{
  "schema_version": "agentpassport.claude_probe.v0",
  "cli": {"found": true, "path": "...", "version": "..."},
  "home": {"path": "...", "exists": true},
  "layout": {"verified": true, "supported": ["..."], "unverified": ["..."]},
  "session": {"id": "...", "records": 0, "unknown_records": 0, "tool_calls": 0, "tool_results": 0, "subagents": 0},
  "capabilities": {"resume": "unknown|verified|unsupported", "mcp_config": "verified|unsupported|unverified"},
  "limitations": []
}
```

### 3.4 S0 验收

1. 对真实本机 Claude Code 数据运行一次，输出 `probe.json`，源文件 sha256 前后一致。
2. 至少一个会话可被完整结构统计，未知行类型有明确计数。
3. 不出现完整用户正文、凭证、环境变量值。
4. 支持矩阵中每一项都是 `verified / unsupported / unverified`，不允许空白。

## 4. Detach

### 4.1 CLI

```text
passport.py detach --source claude
  --session <id>               # 必填
  [--claude-home <dir>]
  [--session-file <path>]      # 仅测试/离线样本使用
  [--repo <path>]              # 校验 cwd 并捕获 Git 现场
  [--capture-git]
  [--handoff <path>]           # 可选 overlay：任务/决策/规则/证据
  --out <passport-dir>
  [--json]
```

`probe` 的 source choices 增加 `claude`；`detach` 的 choices 增加 `claude`。

### 4.2 记录映射

| Claude 会话内容 | Passport 落点 | 规则 |
| --- | --- | --- |
| 用户消息 | `session/turns.jsonl`，`role=user` | 空正文跳过并计数 |
| 助手消息 | 同上，`role=assistant` | 多段文本合并；保留 native 引用 |
| 工具调用 | turn 的 `tool_calls[]` | `call_id` 只用源里的真实 ID，不生成 |
| 工具结果 | 同名 `call_id` 的 `result_excerpt` / `result_ref` | 按调用 ID 配对；未配对进 orphan 证据 |
| 大工具结果 | `session/tool_results/<sha256>.txt` | 复用现有 512KB 截断语义 |
| 子代理/侧链 | `session/subagents/` + `memory/history_index.json` | 不摊平进主会话；识别不了标 unavailable |
| 压缩摘要 | 不映射为原始消息 | 计入 limitations，conversation 标 partial |
| system prompt | `memory/system_prompt.txt` | 只有源里存在才写；`agent.system_prompt_ref` 指向它 |
| 审批/权限 | `tool_calls[].approval` | 只有逐次 decision 才写；否则 `unknown` |
| 模型 | `agent.model` + `manifest.fidelity.model` | 一致才 known；混合模型不猜 |
| 项目规则 | overlay 的 `handoff.json`；`CLAUDE.md` 仅作 project 证据 | 本步不把 `CLAUDE.md` 自动升格为 full policy |
| Git 现场 | `runtime/git/` | `--capture-git` 时复用现有捕获；无仓库则不捕获 |
| 环境变量 | `runtime/env.json` | 只记名字和是否设置，不记值 |
| 进程/打开文件/终端 | `runtime/` 显式 `unavailable` | 不重放、不伪造 |

### 4.3 身份与保真度

- `agent.agent_id`：`ap-claude-<sha256(session_id)[:12]>`。
- `agent.identity_source`：`generated`，并在 detach 报告里写 `agent_id_generated=true`。
- `fidelity.identity`：`missing` 或 `source_metadata_only`，附原因 `claude_session_has_no_agent_identity`；不得写 full。
- `conversation`：主会话所有消息都可核验映射才 full；有未知记录/压缩/侧链未纳入则 partial。
- `tool_trace` / `tool_results`：按真实配对率计算，规则与 Codex 适配器一致。
- `approvals`：没有逐次 decision 就是 missing；不得用权限模式冒充审批记录。
- `system_prompt`：有原文才 full，否则 missing。
- `runtime_env`：names_only（本机捕获）或 missing。
- `memory` / `policy`：只有 overlay 才可能 overlay/full，否则 missing。
- `model`：一致才 known。

结论：即使 Claude 适配器实现完成，`full_agent_transfer` 仍会因为 identity、approvals、runtime 进程等层保持 `false`。这是预期行为，不是缺陷。

### 4.4 输出与原子性

- 先写 `out.tmp-<random>`，校验通过后原子改名为 `--out`；目标已存在且非空则拒绝覆盖。
- `manifest.checksums` 覆盖所有交付文件。
- detach 报告新增：

```json
{
  "detach_id": "...",
  "status": "detached",
  "source": {"kind": "claude", "session_id": "...", "session_file": "...", "version": "..."},
  "source_hashes": {"before": "...", "after": "..."},
  "stats": {"records": 0, "turns": 0, "tool_calls": 0, "tool_calls_with_result": 0, "orphan_tool_results": 0, "subagents": 0},
  "limitations": [],
  "layers": {}
}
```

这份报告就是第二步“迁出锁/状态机”的输入；本步只保证字段稳定、写入原子、失败不留下半成品。

### 4.5 S1 验收

1. 用合成会话样本剥离成功，`validate_passport` 通过，`inspect` 可读。
2. 源目录所有文件 sha256 前后一致。
3. 未知记录、未配对工具结果、压缩摘要都出现在 limitations，不被静默丢弃。
4. 版本/布局不支持时返回 `source_unavailable`，不生成空 Passport。
5. 不写 `~/.claude`、不写源仓库。

## 5. Attach

### 5.1 `claude_workspace`（必达）

CLI：

```text
passport.py attach --passport <dir> --target claude_workspace
  --repo <目标仓库>
  --workspace-root <仓库外的隔离目录>
  [--accept-git-snapshot]
  [--json]
```

行为：

1. 复用现有仓库身份校验与 attach 锁，不新建第二套锁。
2. 在 `workspace-root` 下创建隔离 worktree，禁止直接改原仓库。
3. 有 Git 快照时，按现有 `apply_worktree_layers` / `compare_scene_exact` 恢复并逐层复核；复核失败即中止，不返回半成品。
4. 写 materials：
   - `AGENT_CONTEXT.md`：agent 身份、保真度、缺失项、如何查询 Passport。
   - `runtime/dependencies/` 的依赖清单副本。
   - 不覆盖用户已有的说明文件；需要合并时写独立文件并在报告里列出。
5. 项目级 MCP：
   - 通过 `claude_integrations.py` 探测并写入已验证的配置面（S0 Q12）。
   - 条目固定为 `agenttransfer-passport`，参数包含 `--mcp --passport <abs> --passport-id <id>`。
   - 写入前备份、只合并同名条目、外部同名条目不覆盖。
   - 写入后用 `passport_mcp --check` 真实自检，结果进报告。
   - 如果 S0 无法确认配置面：不写配置，报告 `mcp_unverified`，只交付 materials。
6. 不自动启动 Claude Code、不注入聊天、不打开 UI；只输出用户可复制的启动命令。

报告复用 attach v1，新增：

```json
{
  "target": "claude_workspace",
  "native_session": false,
  "workspace_only": true,
  "workspace": "...",
  "materials": ["..."],
  "claude_integration": {
    "config_surface": "verified|unverified",
    "config_path": "...",
    "check": {"status": "ok|failed|unavailable", "exit_code": 0},
    "backup": "..."
  },
  "git_restore": {"applied": "...", "diffs": []},
  "warnings": ["native_session_not_created", "claude_workspace_only"]
}
```

### 5.2 `claude_session`（门控，不默认承诺）

只有 S4 同时满足以下条件才允许进入开发：

1. 隔离 `CLAUDE_CONFIG_DIR` 下能创建可被 `--resume` 识别的会话。
2. 脚本化启动能完成一次非交互询问，且不依赖 UI 自动化。
3. 模型回答能引用注入内容里唯一的事实（T10 式验证）。
4. 会话文件在询问后仍存在，且能回读注入条目的数量/哈希。
5. 退出码、超时、认证失败、版本不支持都有明确记录。

任一条不满足：

- 不实现 `claude_session`；
- 不把 `native_session` 设为 true；
- 文档和界面只展示 `claude_workspace`；
- 探针证据保留，标 `claude_native_resume_unavailable` 及原因。

S4 通过后，原生挂载也必须：

- 默认在隔离 home 内操作，不直接改用户真实 `~/.claude`；
- 写前备份、写后回读；
- `native_session=true` 仅在“会话被接受 + 模型看见注入 + 回读一致”三项同时成立时出现；
- 不重放工具、不执行终端命令、不调用 `turn/start` 之类的未验证接口。

### 5.3 S2/S4 验收

`claude_workspace`：

1. 原仓库 `git status`、HEAD、worktree 列表前后一致。
2. 隔离 worktree 里 Git 现场与 Passport 快照逐层一致；不一致时 attach 失败。
3. MCP 配置可被 `passport_mcp --check` 验证；外部同名条目不覆盖。
4. 报告 `native_session=false`、`workspace_only=true`。

`claude_session`：

1. 自动化测试只用 fake `claude` 可执行文件，不联网、不用真实凭证。
2. 真人探针由用户执行，输出会话 ID、注入条数、模型回答摘录、回读计数。
3. 三项证据缺一不可，否则不出现在 CLI choices 和产品文案里。

## 6. 代码改动清单

| 文件 | 改动 |
| --- | --- |
| `tools/claude_native.py` | 新增：探针、会话定位、JSONL 解析、turn/tool 构建、manifest/agent 构建、报告 |
| `tools/claude_integrations.py` | 新增：Claude 项目级 MCP 配置探测、合并、备份、自检 |
| `tools/passport.py` | `probe/detach` 增加 `claude`；新增 `detach_claude`；`ATTACH_TARGETS` 增加 `claude_workspace`；S4 通过后再加 `claude_session` |
| `schema/agentpassport.v0.schema.json` | 原则上不改；确需新 `native_ref.kind` 时先升 schema 版本并写迁移说明 |
| `tools/test_claude_native.py` | 新增：合成会话、解析、配对、限制、只读性 |
| `tools/test_phase16_claude_adapter.py` | 新增：CLI、attach、MCP 配置、报告、门控 |
| `docs/ClaudeCode适配说明.md` | 新增：用户如何探针、剥离、挂载、验证 |

不新增第三方依赖；不修改现有冻结测试。

## 7. 测试矩阵

| 编号 | 场景 | 断言 |
| --- | --- | --- |
| T1 | 合成会话：纯消息 | conversation 层按真实映射计算，turns 顺序稳定 |
| T2 | 工具调用与结果配对 | call_id 来自源；结果引用正确；无生成 ID |
| T3 | 未配对工具结果 | 进 orphan 证据，limitations 有计数，tool_results 标 partial |
| T4 | 大工具结果 >512KB | 写 sha256 文件，excerpt 截断，校验和通过 |
| T5 | 未知记录类型 | 不映射、不崩溃、计数进 limitations |
| T6 | 压缩摘要 | 不冒充原始消息，conversation 标 partial |
| T7 | 子代理/侧链 | 文件保留、索引记录；无法识别时 unavailable |
| T8 | 混合模型 | model 不写 known，原因可见 |
| T9 | system prompt 缺失 | 写 missing，不重建 |
| T10 | 版本/布局不支持 | `source_unavailable`，无半成品输出 |
| T11 | 只读性 | 源目录 sha256 前后一致 |
| T12 | `claude_workspace` 隔离 | 原仓库 HEAD/status/worktree 不变 |
| T13 | Git 现场恢复 | 逐层比对一致；不一致即失败 |
| T14 | MCP 配置合并 | 备份、外部同名条目不覆盖、自检结果真实 |
| T15 | 原生探针门控 | 未通过时没有 `claude_session`，不出现 native_session=true |
| T16 | fake CLI 原生探针 | argv 正确、超时/认证失败有记录、不联网 |

回归：`test_passport_mcp`、`test_host_integrations`、`test_phase9_passport_s7`、`test_phase9_passport_s13_host_accept` 必须保持通过。

## 8. 安全与隐私

- 会话里可能有用户隐私、路径、密钥片段。Passport 只落本机；报告不打印正文。
- 不复制 Claude 凭证、OAuth 文件、系统钥匙串内容。
- 不读取与当前会话无关的目录；`--claude-home` 越界路径需显式确认。
- S0/S1 全程离线。
- S4 真人探针会产生一次真实模型调用；必须由用户明确执行，自动化测试不得触发。
- 报告中的路径使用本机可见路径，不做“脱敏后仍可反查”的伪匿名。

## 9. 分步实施与每步验收

| 步骤 | 内容 | 完成标志 |
| --- | --- | --- |
| S0 | 只读探针 + 支持矩阵 | 真实本机 `probe.json`，源文件哈希不变 |
| S1 | detach 核心解析 | 合成会话 → 合法 Passport，`inspect` 可读 |
| S2 | detach 保真度补齐 | T2–T11 全过；limitations 完整 |
| S3 | `claude_workspace` attach | T12–T14 全过；原仓库零改动 |
| S4 | `claude_session` 可行性探针 | 真人证据齐；不过则不实现 |
| S5 | 收口 | 文档、版本号、全量回归、构建；不发布 |

建议每步单独验收，不把 S4 的结论提前写进 S3 的文案。

## 10. 与后续三步的接口

本步只提供稳定、原子、可重放的底层能力，方便第二步接入迁出锁/状态机和桌面应用：

- `detach` 报告固定包含 `detach_id`、`status`、`source_hashes`、`stats`、`limitations`、`layers`。
- detach 只写临时目录，成功后原子发布；失败清理临时目录，不留半成品。
- 第二步可以在外层加锁和状态机：`probing → snapshotting → parsing → verifying → published / failed`，无需改解析器内部。
- 第三步/第四步复用本步的探针与报告约定，但读取 `.zst` rollout 的逻辑必须独立实现，不能塞进 Claude 解析器。

## 11. 风险与回退

| 风险 | 处理 |
| --- | --- |
| Claude Code 版本升级导致字段漂移 | 版本白名单；不匹配即 `source_unavailable`，保留探针证据 |
| 会话包含压缩摘要 | 标 partial，不把摘要当原文 |
| 子代理拓扑复杂 | 保留原始子会话文件 + 索引，不强行摊平 |
| 项目级 MCP 需要用户确认 | 报告写明“需在 Claude 内批准”，不宣称已自动启用；配置面未证实则只给 materials |
| `--resume` 依赖交互/TTY | S4 如实记录；无法脚本化就停止，不用 UI 自动化冒充 |
| 用户拒绝真实模型探针 | L2 不实现，L1 照常交付 |
| 仓库身份不匹配 | 拒绝创建 worktree，不猜仓库 |

## 12. 本步完成定义

满足以下全部条件才算第一步完成：

1. `probe --source claude` 能输出真实、可复核的支持矩阵。
2. 合成会话与一份真实会话都能 detach 成合法 Passport，且源零改动。
3. `claude_workspace` attach 能在隔离 worktree 恢复 Git 现场并写入 MCP 配置或明确 `mcp_unverified`。
4. 报告字段完整，`native_session=false` 除非 S4 三项证据齐全。
5. 回归测试通过；未运行 A11、未运行最终 `verify.py`、未发布。
6. 文档写清 L1/L2 的差别，不把 L1 描述成“接管原会话”。
