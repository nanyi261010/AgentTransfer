# Claude Code 适配说明（第十六阶段）

本说明对应 `--source claude`（S0 探测 / S1-S2 detach）与 `--target claude_workspace`（S3 隔离工作区）。
**不包含** `claude_session` 原生水合：本轮没有真实模型调用证据，不实现、不宣传、也不把
`claude_session` 放进 `ATTACH_TARGETS`。

## 1. 只读边界

- 只读 Claude home：默认 `CLAUDE_CONFIG_DIR`，否则 `~/.claude`；可用 `--claude-home` 显式覆盖。
- 会话文件只按已验证布局读取：`<home>/projects/<group>/<session-id>.jsonl`。
- 版本白名单：`2.1.330`（S0 真实验证）。其他版本返回 `unsupported_version`，不生成空 Passport。
- 不写 `~/.claude`、不修改源会话、不复制源文件；detach 前后对源目录做 sha256 复核。
- 不重放工具、不执行终端、不打开 UI、不调用模型。

## 2. S0 只读探测

```powershell
python tools/passport.py probe --source claude `
  --claude-home "$env:USERPROFILE\.claude" `
  --session <session-id> `
  --out claude-probe --json
```

- `--claude-bin` 或环境变量 `CLAUDE_BIN` 可指定 CLI；CLI 不在 PATH 时 probe 仍可运行，只是 CLI 能力标 `unverified`。
- 证据目录包含 `probe.json`、`sessions.json`、`session-<id>.json`；只记录计数、字段名、哈希，不记录消息正文。
- `probe.json.capabilities` 每项都是 `verified` / `unsupported` / `unverified`，没有空白项。
- MCP 配置面通过临时项目 + 隔离 `CLAUDE_CONFIG_DIR` 运行 `claude mcp list` 验证，不读取用户配置、不调用模型。

## 3. S1-S2：detach

```powershell
python tools/passport.py detach --source claude `
  --claude-home "$env:USERPROFILE\.claude" `
  --session <session-id> `
  --out out\my.passport --json
```

可选：

- `--session-file <file.jsonl>`：离线/测试样本，必须同时给 `--session`。
- `--repo <path>`：校验会话 `cwd`；配合 `--capture-git` 捕获当前仓库 Git 现场。
- `--handoff <handoff.json>`：可选 overlay，复用现有任务/决策/证据/规则/Guard 合并逻辑；项目身份未知时必须显式 `--allow-unknown-project`。

映射规则：

- `user` / `assistant` 转 turn；同一 `message.id` 的助手块合并为一条消息。
- `tool_use.id` 与 `tool_result.tool_use_id` 配对；`user.permissionDecision` 写逐次审批。
- `result_excerpt` 保留短结果；超过 2000 字符写 `session/tool_results/<sha256>.txt`，超过 512KB 截断并记录 limitation。
- 孤儿工具结果写 `session/orphan_tool_results.jsonl`；不补造 call_id。
- `isSidechain` 记录写 `session/subagents/records.jsonl`，不摊平进主会话；拓扑不可用标 `unavailable`。
- `thinking`、`attachment`、`api-request*`、`queue-operation`、`cost-state` 等不映射为消息，只计数并写入 limitations。
- system prompt 没有可核验来源时 `fidelity.system_prompt = missing`，不写 `memory/system_prompt.txt`。
- 混合模型不写 known；`agent.model.name = mixed`，`known = false`。
- 缺少有效时间戳的消息跳过并计数，不伪造时间。
- 输出先写 `out.tmp-*`，通过 Schema 和 checksum 校验后再原子改名；失败不留半成品。

## 4. S3：claude_workspace attach

```powershell
python tools/passport.py attach --target claude_workspace `
  --passport out\my.passport `
  --repo D:\path\to\repo `
  --workspace-root D:\path\outside-repo\workspaces `
  --claude-bin "C:\path\to\claude.exe" --json
```

- 复用现有仓库身份校验、attach 锁、`apply_worktree_layers` 与 `compare_scene_exact`。
- 隔离 worktree 建在仓库外；原仓库 HEAD / `git status` 前后一致。
- 有 Git 快照时逐层恢复；没有快照时在 HEAD 创建干净 worktree，报告 `runtime_git_missing`。
- `materials/AGENT_CONTEXT.md`、`session/summary.md`、`runtime/dependencies.json` 等写入隔离工作区，不覆盖用户文件。
- `--accept-git-snapshot` 与现有 TRAE 工作区语义一致：快照 HEAD 与当前 HEAD 不同且未显式接受时拒绝恢复。
- `native_session = false`、`workspace_only = true`、`session_injection = none`。

## 5. 项目 MCP

attach 会先验证当前 Claude Code 是否读取项目 `.mcp.json`：

- 已验证：写入/合并固定条目 `agenttransfer-passport`，参数包含
  `--mcp --passport <abs> --passport-id <id>`；写入前备份原 `.mcp.json`。
- 只合并同名条目；外部同名条目不覆盖，报告 `mcp_entry_conflict`。
- 写入后真实执行该条目 + `--check`，结果进 `claude_integration.check`。
- 未验证：不写配置，报告 `mcp_unverified`，只交付材料。
- Claude Code 对项目 `.mcp.json` 通常需要用户在 `/mcp` 中批准；写入成功不等于自动启用，报告会带
  `mcp_requires_claude_approval`。

## 6. 保真度与缺口

真实会话示例（49 条记录、13 条会话记录、1 次工具调用）detach 结果：

- `identity = source_metadata_only`，`agent.identity_source = generated`。
- `conversation = partial`（thinking 块/系统注入 attachment 未映射为正文）。
- `tool_trace = full`、`tool_results = full`、`approvals = full`、`model = known`。
- `runtime_git = missing`（未提供 `--repo --capture-git`）、`system_prompt = missing`、`memory/policy = missing`。
- `full_agent_transfer = false`。

## 7. 为什么没有 claude_session

`claude_session` 需要同时证明：原生线程/会话入口、历史注入接口、工具结果注入、身份连续性和真实
`--resume` / `--print` 行为。本轮只验证了 CLI `--help` 的存在，没有真实模型调用证据，因此：

- `claude_session` 不在 `ATTACH_TARGETS`。
- attach 报告固定 `native_session = false`。
- 任何“已恢复原会话 / 已续接原生线程”的说法都不成立。

后续若要实现，必须先取得用户显式同意的真实模型调用证据，再按开发书 S4 的五个条件逐条验收。
