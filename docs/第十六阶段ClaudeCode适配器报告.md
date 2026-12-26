# 第十六阶段 Claude Code 适配器报告

日期：2026-12-05
范围：开发书 S0-S3（只读 probe、S1/S2 detach、S3 `claude_workspace`）。
**未实现**：`claude_session`、A11、最终 `verify.py`、发布流程。

## 1. 结论

- `probe --source claude` 已在真实本机 Claude Code 2.1.330 数据上跑通，输出支持矩阵与逐会话结构统计。
- `detach --source claude` 可生成通过 Schema/checksum 校验的 Passport；真实样本 7 turns、1 次工具调用，源目录 sha256 前后一致。
- `attach --target claude_workspace` 可在仓库外创建隔离 worktree，写入材料与项目 `.mcp.json`；真实 MCP 自检通过，原仓库 HEAD/status 不变。
- `claude_session` 没有实现，也不在 `ATTACH_TARGETS`；没有任何报告把 Claude attach 写成原生会话恢复。
- `full_agent_transfer` 仍为 `false`。

## 2. S0 只读探测

### 2.1 环境

- CLI：Claude Code `2.1.330`（Claude Desktop 随带的 `claude.exe`，通过 `--claude-bin` 指定；不在 PATH）。
- 默认 `~/.claude` 存在但没有会话；真实会话位于 Claude Desktop 的 local-agent-mode 嵌套 home，使用
  `--claude-home` 显式指定后读取，不扫描其他目录。
- 选中会话：`dbc1d4c3-c349-467a-a646-090d845646bb`。

### 2.2 实测结果

| 项目 | 结果 |
|---|---|
| 会话文件布局 | `projects/<group>/<session-id>.jsonl`，逐行 JSON 对象 |
| 记录数 | 49 |
| user/assistant 会话记录 | 13 |
| 消息/turn 映射 | 7 |
| 工具调用 / 结果 | 1 / 1 |
| 孤儿工具结果 | 0 |
| 未知记录类型 | 0 |
| 子代理 sidechain | 0 |
| 解释失败行 | 0 |
| 源目录 sha256 前后一致 | 是 |

支持矩阵（无空白项）：

| 能力 | 状态 | 依据 |
|---|---|---|
| resume | unverified | CLI `--help` 有入口，未做真实模型恢复 |
| mcp_config | verified | 临时项目 `.mcp.json` 被 `claude mcp list` 识别为待批准 |
| system_prompt | unverified | 只有 `api-request-blob` 的 role=system，来源未证明，不当作原生 system prompt |
| approvals | verified | `user.permissionDecision` 逐次记录 |
| subagents | unverified | 观察到 `isSidechain` 字段，未观察到 true 记录/拓扑 |
| compaction | unverified | 样本无压缩记录 |
| model | verified | `assistant.message.model` 可读；同会话混合模型会标 unknown |
| title | unverified | 会话 JSONL 未观察到标题字段，display_name 标 generated |

证据：`dist/phase16/claude-probe/probe.json`、`sessions.json`、`session-<id>.json`。

### 2.3 不映射但保留计数的内容

- `api-request*` 请求快照：5 条；其中 role=system 的 blob 不作为原生 system prompt。
- `attachment` 系统注入上下文：11 条；没有当作 user 消息。
- `thinking` 块：4 个；没有写入会话正文。
- `queue-operation`、`atis-latch`、`last-prompt`、`tools-used`、`cost-state`、`mode` 等按元数据计数。

## 3. S1-S2：detach

真实样本 detach 结果：

| 指标 | 值 |
|---|---|
| turns | 7 |
| message_count | 6 |
| tool_calls | 1 |
| checksums_verified | 15 |
| full_agent_transfer | false |
| source_hashes.unchanged | true |

分层保真度：

- `identity = source_metadata_only`，`agent.identity_source = generated`。
- `conversation = partial`（thinking / 系统注入 attachment 未映射为正文）。
- `tool_trace = full`、`tool_results = full`、`approvals = full`、`model = known`。
- `runtime_git = missing`、`runtime_env = names_only`、`memory/policy = missing`、`system_prompt = missing`。

真实 Passport：`dist/phase16/claude-passport`；报告：`dist/phase16/real-detach-report.json`。

实现要点：

- 版本/布局门控：仅接受 `2.1.330`；缺失 version、未知 version、非 JSONL 行均 `source_unavailable`/`unsupported_version`，不生成空 Passport。
- 同一 `message.id` 的助手块合并；`tool_use.id` 与 `tool_result.tool_use_id` 配对；孤儿结果进 `session/orphan_tool_results.jsonl`。
- 超过 2000 字符的工具结果写 `session/tool_results/<sha256>.txt`；超过 512KB 截断并记录 limitation。
- `isSidechain` 记录保留到 `session/subagents/records.jsonl`，不摊平进主会话。
- 缺少有效时间戳/空消息跳过并计数，不伪造时间或正文。
- `--handoff` overlay 复用现有 task/decisions/evidence/rules/Guard 合并；项目身份未知必须显式 `--allow-unknown-project`。
- 输出先写 `out.tmp-*`，Schema 与 checksum 通过后一次 rename；失败不留半成品。

## 4. S3：claude_workspace

真实 Passport attach 到临时 Git 仓库：

| 项目 | 结果 |
|---|---|
| 隔离 worktree | 仓库外，`workspace-ap-claude-.../worktree` |
| native_session | false |
| workspace_only | true |
| session_injection | none |
| materials | 5 个文件（AGENT_CONTEXT.md、README.txt、runtime/README.md、runtime/dependencies.json、session/summary.md） |
| MCP 配置面 | verified |
| `.mcp.json` | 已写入固定 `agenttransfer-passport` 条目 |
| `passport_mcp --check` | ok |
| 原仓库 HEAD/status | 不变 |
| 警告 | `mcp_requires_claude_approval`（需在 Claude 内批准） |

报告：`dist/phase16/real-attach-report.json`。

Git 快照路径也通过自动化测试验证：dirty 仓库 `--capture-git` 后重置，再 attach 可恢复已暂存/未暂存/未跟踪层，`diffs = []`，身份校验 `verified`。

MCP 规则：

- 先验证 `.mcp.json` 确实被当前 CLI 读取；未验证时只交付材料并报告 `mcp_unverified`。
- 写入前备份 `.mcp.json`；只合并 `agenttransfer-passport` 同名条目，外部同名条目不覆盖。
- 写入后用配置里的真实命令执行 `--check`，结果进报告。
- 不声称 MCP 已自动启用：项目级服务器通常需要 Claude 内批准。

## 5. 测试与回归

新增：

- `tools/test_claude_native.py`：15 项（纯消息、工具配对、孤儿、大结果、未知记录/块、压缩、sidechain、混合模型、版本门控、探针脱敏、哈希不变）。
- `tools/test_phase16_claude_adapter.py`：15 项（原子 detach、只读源、overlay、Git 快照恢复、隔离工作区、MCP 合并/备份/冲突/自检、fake CLI 超时/认证失败、`claude_session` 门控）。
- 新增合计 30 项，全部通过。

回归：

| 套件 | 结果 |
|---|---|
| phase 9 全套 | 159 项通过 |
| phase 11 | 24 项通过 |
| phase 12 | 8 项通过 |
| phase 13 | 13 项（10 项真实验收默认 skip） |
| phase 8 guard | 21 项通过 |
| review_gate workspace | PASS |

## 6. Schema 变更

为支持真实来源类型，做了两处向后兼容的 enum 扩宽：

- `sourceRef.kind` 增加 `claude`。
- 扁平 `fidelity.identity` 增加 `source_metadata_only`、`missing`，与分层 fidelity 已有状态一致。

没有新增文档类型、没有改变必填字段、没有改动冻结测试。

## 7. 未实现与风险

- `claude_session`：未实现。缺少真实模型调用下的 resume / history injection / tool-result injection / identity continuity 证据，不满足开发书 S4 的五个条件。
- `resume` 仅验证了 CLI 入口存在，行为未验证。
- system prompt 没有可核验原生来源，固定 `missing`。
- 子代理拓扑、压缩记录：样本未覆盖，标 `unverified`；后续版本必须重新 probe 并扩充白名单。
- MCP 写入成功不等于 Claude 自动启用，需要用户批准。
- 本轮未执行 A11、最终 `verify.py` 或发布流程。
