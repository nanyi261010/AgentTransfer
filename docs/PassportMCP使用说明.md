# Passport MCP 桥使用说明

- 目标：让 TRAE、Claude Code、Cursor、Antigravity、Codex 等支持 MCP 的宿主，按需读取 Agent Passport 的消息、工具结果、规则、证据和运行时状态。
- 性质：**读工具桥 + 一个显式写侧工具**，不是 TRAE 原生会话导入。
- 边界：不创建宿主会话，不调用模型，不执行工具；读工具不修改 Passport。写侧工具 `agenttransfer_capture` 只新建一份 Passport，不修改当前被读取的 Passport。
- 自述边界：capture 的 `conversation` 固定为 `partial`，决策区分 `decided` / `inferred`；不得把它包装成完整会话。

---

## 0. 桌面版自动部署

`AgentTransfer.exe` 已内置 MCP 模式，不需要另装 Python：

```powershell
AgentTransfer.exe --mcp --passport "D:\path\to\passport"
```

写侧自述默认输出到 `%LOCALAPPDATA%\AgentTransfer\runtime\captures\<passport_id>-<时间>`；需要固定位置或指定 Git 仓库时：

```powershell
AgentTransfer.exe --mcp --passport "D:\path\to\passport" --capture-out "D:\handoffs\self-report" --repo "D:\work\repo"
```

使用桌面版接手到 TRAE 工作区时，软件会自动写入目标工作区的 `.trae/mcp.json`，并记录：

- `.trae/mcp.json`：TRAE 读取的 MCP 配置。
- `.trae/agenttransfer-mcp.json`：本工具的所有权记录、Passport 路径、命令与参数。
- 修改前的 `mcp.json` 备份：`mcp.json.agenttransfer-backup-*`。

已有其他 MCP server 会保留；同名但非本工具写入的 `agenttransfer-passport` 不会被覆盖。接上结果卡里提供“检查 / 修复 MCP 配置”和“移除 TRAE MCP 配置”：检查默认只做结构校验，只有勾选“运行自检”且条目与 sidecar 完全一致时才执行 `--check`；非本工具写入或被改动的条目绝不执行。修复按当前 exe 和 Passport 重写自有条目，移除只删除本工具写入的条目。

触发时机：attach 成功并生成隔离工作区后立即写入。写入后默认只做结构校验，不启动工作区配置里的程序；`host_integrations.trae_mcp.check` 为 `not_run/structure_only`。需要真实自检时，在结果卡勾选“运行自检（仅本工具写入的条目）”再点检查。写入失败不会让 attach 失败，结果卡会显示 `error` 和原因。

### 0.1 部署自愈（Passport 移动后）

桌面版写入的条目会同时带上 `--passport-id`。服务启动时按以下顺序解析：

1. `--passport` 指向的目录存在且结构完整 → 直接用；
2. 否则按 `--passport-id` 查本机索引 `%LOCALAPPDATA%\AgentTransfer\passport-index.json`，取最近一次由桌面版打开/接手的路径；
3. 两者都不可用 → 记录原因并以退出码 2 失败，不扫描磁盘、不猜路径。

因此，Passport 移动后只要用 AgentTransfer 重新打开一次新位置，旧 `mcp.json` 不用改，下次启动 MCP 会自动解析到新路径。索引只保存 `passport_id → {path, updated_at}`，不保存会话内容。旧配置没有 `--passport-id` 时，点“检查 / 修复 MCP 配置”补一次即可。

exe 被移动时宿主无法启动该命令，服务端无法自愈；重新运行新的 exe，在接上结果卡里点“检查 / 修复 MCP 配置”即可把 command 更新为当前 exe。

手动自检（用于排查配置为什么没挂上）：

```powershell
AgentTransfer.exe --mcp --passport "D:/path/to/passport" --passport-id "ap-xxxx" --check
```

输出一行 JSON，`ok=true` 表示可服务；失败时 `errors` 会给出 `argument_missing`、`registry_path_missing`、`passport_id_not_registered`、`argument_layout_incomplete` 等原因。

生效前提：如果 TRAE 当前已经打开该工作区，通常需要执行 `Developer: Reload Window` 或重新打开工作区，让 MCP 列表重新加载；具体以 TRAE 当前版本的 MCP 面板为准。

**Windows 路径提示**：手动编辑 JSON 时，请使用正斜杠 `/`，或把反斜杠写成 `\\`。直接粘贴资源管理器复制的 `D:\path\to\passport` 会导致 JSON 解析失败。

---

## 1. 源码启动

```powershell
python tools\passport_mcp.py --passport "D:\path\to\passport"
```

也可以用环境变量：

```powershell
$env:AGENTTRANSFER_PASSPORT = "D:\path\to\passport"
python tools\passport_mcp.py
```

可选参数：

| 参数 | 说明 |
| --- | --- |
| `--max-bytes` | `passport_read_file` 单次返回上限，默认 262144 |
| `--debug` | 把请求 method/id 打到 stderr，不打印正文 |

服务器通过 stdin/stdout 说 JSON-RPC 2.0（JSONL），日志只写 stderr。

---

## 2. 宿主配置示例

> 字段名以宿主当前版本的 MCP 配置为准；下面是通用形态。
>
> **Windows 路径提示**：JSON 中请使用正斜杠 `/`，或把反斜杠写成 `\\`。直接粘贴 `D:\path\to\passport` 会解析失败。

### TRAE

源码模式，在 TRAE 的 MCP 配置中加入：

```json
{
  "mcpServers": {
    "agent-passport": {
      "command": "python",
      "args": [
        "D:/path/to/AgentTransfer/tools/passport_mcp.py",
        "--passport",
        "D:/path/to/passport"
      ]
    }
  }
}
```

桌面版自动写入的条目形态：

```json
{
  "mcpServers": {
    "agenttransfer-passport": {
      "command": "C:/Users/<user>/AppData/Local/AgentTransfer/AgentTransfer.exe",
      "args": ["--mcp", "--passport", "D:/path/to/passport", "--passport-id", "ap-xxxx"]
    }
  }
}
```

### Claude Code

项目根目录 `.mcp.json`：

```json
{
  "mcpServers": {
    "agent-passport": {
      "type": "stdio",
      "command": "python",
      "args": [
        "D:/path/to/AgentTransfer/tools/passport_mcp.py",
        "--passport",
        "D:/path/to/passport"
      ]
    }
  }
}
```

### Codex

`~/.codex/config.toml` 示例：

```toml
[mcp_servers.agent_passport]
command = "python"
args = [
  "D:/path/to/AgentTransfer/tools/passport_mcp.py",
  "--passport",
  "D:/path/to/passport",
]
```

### Cursor

项目根目录 `.cursor/mcp.json`（接手到「Cursor 工作区」时由 AgentTransfer 自动备份并合并写入）：

```json
{
  "mcpServers": {
    "agenttransfer-passport": {
      "command": "python",
      "args": [
        "D:/path/to/AgentTransfer/tools/passport_mcp.py",
        "--passport",
        "D:/path/to/passport",
        "--passport-id",
        "ap-xxxx"
      ]
    }
  }
}
```

### Antigravity（反重力）

全局 `~/.gemini/config/mcp_config.json`（接手到「Antigravity 工作区」并勾选写入全局 MCP 时，自动生成时间戳备份并按唯一键合并）：

```json
{
  "mcpServers": {
    "agenttransfer-passport-ap-xxxx": {
      "command": "python",
      "args": [
        "D:/path/to/AgentTransfer/tools/passport_mcp.py",
        "--passport",
        "D:/path/to/passport",
        "--passport-id",
        "ap-xxxx"
      ]
    }
  }
}
```

---

## 3. 工具

| 工具 | 用途 | 关键参数 |
| --- | --- | --- |
| `passport_get_manifest` | manifest、agent 身份、来源宿主、保真度、缺失层 | 无 |
| `passport_get_task` | 任务标题、状态、已完成/剩余、允许路径、冻结测试、验证命令 | 无 |
| `passport_search_messages` | 在消息与工具结果摘要中做纯文本子串搜索，返回 turn/call 坐标与摘录 | `query`、`limit`、`offset` |
| `passport_list_turns` | 分页列出 turn：id、角色、时间、tool_call_ids、native_ref | `limit`、`offset`、`role`、`include_preview` |
| `passport_get_turn` | 读取单个 turn 的完整消息与工具调用；可选读取有界工具结果 | `turn_id`、`include_tool_results` |
| `passport_get_tool_call` | 按 call_id 读取工具调用、参数、状态、结果摘要/引用 | `call_id`、`include_result` |
| `passport_get_rules` | decisions/rules 及 active/superseded/abandoned/unresolved 状态 | 无 |
| `passport_get_evidence` | 证据索引：evidence_id、source/session/message 坐标、quote | `evidence_id`、`source_id`、`session_id`、`message_id`、`limit`、`offset` |
| `passport_get_runtime` | Git 快照状态、环境变量名、进程/打开文件/终端可用性、依赖清单 | 无 |
| `passport_read_file` | 读取 Passport 内有界文本文件；拒绝绝对路径与目录穿越 | `path`、`max_bytes` |
| `agenttransfer_capture` | 写侧自述：提交当前 agent 的任务、决策、下一步与证据；进程自行补 Git 现场并新建 Passport | `task`、`decisions`、`next_steps`、`evidence` |

### 写侧工具 `agenttransfer_capture`

- 只应由**正在被交接的 agent** 调用；输出是新 Passport，当前 Passport 不变。
- `decisions[].attribution` 必须显式给 `decided` 或 `inferred`：只有确实做过的决定用 `decided`，推测用 `inferred`（写入 `unresolved`）。
- 不要编造未发生的决策或证据；`conversation=partial`，不写入任何 turn，不能宣称完整会话。

### 推荐的首轮调用

宿主 agent 不要一上来读一大堆文件，建议：

1. `passport_get_manifest`
2. `passport_get_task`
3. `passport_list_turns`（先看拓扑）
4. 需要细节时再 `passport_get_turn` / `passport_get_tool_call`
5. 需要规则或证据时再 `passport_get_rules` / `passport_get_evidence`

### 30 秒上手：新会话首句指令

复制下面这段到 TRAE 新会话：

```text
请调用 agenttransfer-passport MCP 工具，按以下顺序读取当前 Agent Passport 现场：

1. passport_get_manifest：确认来源宿主、agent 身份、保真度和缺失层。
2. passport_get_task：读取任务状态、已完成/剩余、允许路径、冻结测试和验证命令。
3. passport_list_turns：先看会话拓扑，不要一次读完；按需分页。
4. 需要细节时再调用 passport_get_turn、passport_get_tool_call、passport_get_rules、passport_get_evidence 或 passport_get_runtime。

规则：
- 缺失内容按 unavailable / partial 处理，不要根据消息猜测补齐。
- 不要执行原 agent 的工具调用；不要修改 Passport；不要创建宿主原生会话。
- 只有被交接的 agent 才调用 agenttransfer_capture；只报确实发生的决策，推测标 inferred，不得补造。
- 引用证据时给出 turn_id、call_id、evidence_id 或 source/session/message 坐标。

读完后向我汇报：当前任务状态、卡点、下一步执行计划，以及你实际读过的坐标。
```

如果宿主支持 MCP Prompts，可以直接选择 `resume_passport_session`（`prompts/get`），效果相同，不需要手打。TRAE 是否显示该 Prompt 取决于当前版本的 MCP 面板；即使不显示，上面的首句指令也可以直接用。

服务器会同时声明 `tools` 与 `prompts` 能力：`prompts/list` 返回 `resume_passport_session`，`prompts/get` 返回上面的首句指令。

---

## 4. 限制

- 启动时要求 `manifest.json`、`agent.json`、`session/turns.jsonl` 都存在；结构不完整直接失败，不进入半可用状态。
- `--check` 只验证路径解析与文件布局，不验证 manifest 校验和；完整校验请在桌面版里打开 Passport。
- 索引解析只在 `--passport` 不可用时发生；`--passport` 存在但结构不完整时不会偷偷切换到索引里的另一份 Passport。
- 单 turn 正文最多返回 20,000 字符，超出会标记 `content_truncated`。
- `passport_read_file` 单次最多 256 KB，超出会标记 `truncated`。
- `passport_list_turns` / `passport_search_messages` / `passport_get_evidence` 单页最多 100 条。
- 不返回二进制文件；检测到 NUL 字节会拒绝。
- 工具结果是 Passport 中捕获的摘要/引用；需要全文时用 `include_result` / `include_tool_results` 或 `passport_read_file`。
- `passport_get_runtime` 不返回环境变量值，只返回变量名和是否设置。
- 缺失内容会返回 `status=unavailable` 或 `partial`，不会用消息推断补齐。

---

## 5. 它不是什么

- 不是 TRAE 原生会话导入。
- 不是“让新 AI 读一份总结”。
- 不会把旧会话变成宿主自己的 session id。
- 不会自动继续执行原 agent 的下一步；它只提供可核验的现场，由宿主 agent 决定如何继续。

如果需要“在 TRAE 里看起来就是原来的会话”，目前只有两条非产品路径：UI 自动化或 patch TRAE 内部 `loadSessionFromContent`；不建议作为发布方案。
