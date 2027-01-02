# 第三十一阶段 Antigravity 与 Cursor 五端互通报告

- **阶段**：31（开发书 v1.1.0）
- **完成日期**：2027-01-01
- **交付状态**：已完成代码实现、自动化测试与核心回归验证

---

## 1. 目标与硬约束核对

本阶段将 AgentTransfer 从 Codex / Claude Code / TRAE 三端升级为 **Claude Code ↔ Codex ↔ Cursor ↔ Antigravity ↔ TRAE 五端互通**，新增两条本地只读会话交出链路与隔离工作区接手目标，并完成工作台与统一控制台界面升级。

| 硬约束 | 执行情况 |
| --- | --- |
| 零第三方依赖 | 全部新增模块仅使用 Python 3.10+ 标准库（`sqlite3`、`json`、`pathlib`、`urllib.parse`、`hashlib` 等），未引入任何第三方包。 |
| 源存储 100% 只读 | Cursor 使用 `sqlite3.connect("file:...?mode=ro", uri=True)` + `PRAGMA query_only=ON`，仅执行主键文本范围查询，不整库拷贝、不执行无索引全表扫描或 `LIKE`，不读取 `agentKv:*` / `checkpointId:*`；Antigravity 优先以 `?mode=ro` 只读打开索引库，仅 Windows 锁/IO 报错且文件小于 64MB 时使用临时只读快照并清理。 |
| 工程诚实披露 | `full_agent_transfer` 恒为 `false`；不宣称恢复/创建宿主原生聊天窗口；`system_prompt` 统一为 `missing`；环境变量仅记录名称（`names_only`）；落盘前执行确定性脱敏。 |
| 8k 上下文与单一启动正文 | 两个新接手目标复用 `context_filter.py` 的 `agenttransfer.context-plan.v1`，默认 `8000 tokens`、安全系数 `1.25`；工作区根目录仅写一份 `AGENTTRANSFER_HANDOFF.md`，宿主规则文件仅写受管短引导与相对路径引用，历史明细通过 `../materials/history/index.json` 按需检索。 |
| 既有核心回归零破坏 | 开发书指定的 7 个核心回归套件全部 `OK`；`node --check app/host/host.js` 与 `node --check app/host/console.js` 均返回 0。 |

---

## 2. 修改文件清单

### 新增文件
- `tools/antigravity_native.py`：Antigravity 只读探测、会话索引过滤、transcript 回填与解析、工具调用配对、保真度/Manifest 构建、脱敏证据写出。
- `tools/cursor_native.py`：Cursor 只读探测、`cursorDiskKV` 范围查询、`workspaceStorage` 项目映射、气泡与 `toolFormerData`/审批解析、JSONL 双保险回退、脱敏证据写出。
- `tools/test_phase31_antigravity.py`：Antigravity 双向适配与 UI 静态/接口联合测试（6 项）。
- `tools/test_phase31_cursor.py`：Cursor 双向适配与安全边界测试（5 项）。
- `docs/第三十一阶段Antigravity与Cursor五端互通报告.md`：本报告。

### 修改文件
- `schema/agentpassport.v0.schema.json`：`sourceRef.kind` 枚举扩展 `antigravity`、`cursor`。
- `tools/passport.py`：`_detach_native_sessions` 公共原生交出链路、`detach_antigravity` / `detach_cursor`、`attach_antigravity_workspace` / `attach_cursor_workspace`、来源保真度与 `source_probe`（含 Cursor `query_log` 汇总）、原生打开辅助接口。
- `tools/attach_dispatch.py`：新增 `antigravity_workspace`、`cursor_workspace` 目标与 `TARGET_AUTOMATION`，受管入口文件写出与重接刷新。
- `tools/host_integrations.py`：新增 Cursor 项目级 MCP、Antigravity 工作区 MCP 与全局 `mcp_config.json` 的配置/检查/修复/移除，备份、sidecar、保留其他 servers、同名外部条目保护；修复托管 MCP 默认从 manifest 推导 `passport_id`，避免单独 configure 后被误判为 `stale`。
- `tools/context_filter.py`：Cursor 规则指针、Antigravity 规则指针与 `GEMINI.md` 受管块，接入统一 8k 预算和入口通道记录。
- `tools/source_adapters.py`：来源探测与统一数据源接入 Antigravity/Cursor，默认保留旧三端行为，五端模式需显式启用或传入新来源路径。
- `tools/unified_store.py`：保持旧三端 `SOURCE_ORDER`，新增五端顺序 `FIVE_SOURCE_ORDER`。
- `tools/unified_data.py`：五端数据汇总适配。
- `tools/unified_console.py`：统一控制台五端来源标签、指标与切换目标支持。
- `tools/detach_jobs.py`：交出任务入口支持 Antigravity/Cursor。
- `tools/agenttransfer_host.py`：宿主环境探测、`passport/detach-start` 分派、`passport/attach`、`passport/mcp-inspect|repair|remove`、新增 `passport/open-cursor` / `passport/open-antigravity` 路由、目录选择与 CLI 路径参数注入。
- `app/host/index.html`：来源标签六项顺序、全局唯一“已过滤后台子代理”胶囊、新增 Cursor/Antigravity 交出面板、3×2 目标卡片网格、结果区打开按钮。
- `app/host/host.js`：六端来源切换与隐藏计数绑定、Cursor/Antigravity 探测/刷新/保存/交出、目标选择与文案动态联动、接手结果与 MCP 操作分派、`open-cursor` / `open-antigravity` 按钮绑定。
- `app/host/host.css`：`.target-grid` 使用 `repeat(auto-fit, minmax(210px, 1fr))` 且 `max-width: 840px`，新增来源图标色、徽标与表格样式。
- `app/host/console.html`、`app/host/console.js`、`app/host/console.css`：统一控制台五端文案、来源标签与徽标配色。

---

## 3. 核心实现摘要

### 3.1 Schema 与来源接入
- `sourceRef.kind` 契约扩展 `antigravity`、`cursor`；后端来源白名单、摘要与统一数据层同步支持。
- 旧三端行为保持兼容：默认未启用五端模式时，统一数据探测仍返回旧三端；显式启用新来源或宿主传入 `antigravity_home` / `cursor_home` / `cursor_cli_home` 后进入五端模式。

### 3.2 Antigravity 只读解析
- 发现优先级：显式 `--antigravity-home` → `ANTIGRAVITY_HOME` → `~/.gemini/antigravity`。
- 隐藏规则覆盖：`nesting_depth > 0`、`parent_conversation_id` 非空、出现在 `conversation_parents`、`agent_name` 非空、`killed`、`conversations_fts.archived`、`step_count <= 0` 且 transcript 缺失/为空；隐藏记录保留在扫描结果中并标记 `visible=false` 与原因，计入 `hidden_count`。
- 索引库不可用时回退枚举 `brain/*` transcript 并标记 `summary_db_missing`。
- 解析 `transcript.jsonl` 时按 `step_index` 从 `transcript_full.jsonl` 回填截断字段；`USER_INPUT/USER_EXPLICIT` 映射用户消息，`PLANNER_RESPONSE` 映射助手消息且 `thinking` 不进入可见正文；`GENERIC` 与最近未闭合的工具调用按 LIFO 配对；`SYSTEM` / 系统错误仅保留事件/错误摘要，不作为用户输入。
- 媒体仅记录类型与文件名摘要，不带走本机绝对路径；落盘前统一脱敏 `sk-...` 等敏感值。

### 3.3 Cursor 只读解析与高性能查询
- 发现优先级：显式 `--cursor-home` / `CURSOR_USER_DIR` → Windows `%APPDATA%\Cursor\User`、macOS、Linux 默认目录；辅助 CLI transcript 目录为 `~/.cursor`。
- `detect_cursor()` 仅在解析到的 User 目录真实存在时返回 `found=true`；仅存在 CLI transcript 时仍可由 `scan_sessions()` / `load_session()` 作为 `agent_transcripts_jsonl` 回退层读取，但不会把未安装桌面端的机器伪装为已检测到 Cursor。
- `cursorDiskKV` 仅使用两条主键范围查询：
  - `SELECT key, value FROM cursorDiskKV WHERE key >= 'composerData:' AND key < 'composerData;'`
  - `SELECT key, value FROM cursorDiskKV WHERE key >= ? AND key < ? ORDER BY key`（参数为 `bubbleId:<composerId>:` 与 `bubbleId:<composerId>;`）
- 完全不查询 `agentKv:*`、`checkpointId:*`，不使用 `LIKE` 或无索引全表扫描；所有实际执行的查询记录到 `query_log`，随 detach 的 `source_probe.query_log` 输出，便于审计。
- `workspaceStorage/*/workspace.json` 的 `folder` URI 解码还原中文/Windows 项目路径；读取同目录 `state.vscdb` 的 `ItemTable`（`composer.composerData` / `workbench.panel.aichat.view.aichat.chatdata`）建立 `composerId → project_path` 与工作区摘要标题。
- 标题优先级：composer `name` → 工作区摘要 `name` → 首条用户消息前 24 字 → `未命名会话`；气泡顺序优先按 `fullConversationHeadersOnly` 的 `bubbleId` 顺序还原，其次内联 `conversation`，最后按 `createdAt` / 键序回退。
- `bubble.type==1` 映射用户、`type==2` 映射助手；`toolFormerData` 解析工具名、参数、结果、`userDecision`（`accepted` 归一为 `user_approved`）、`toolCallId`、`exitCode`；支持 `relevantFiles` 与 `tokenCount` 统计；空壳 composer 标记 `empty`、归档标记 `archived`。
- 当 `cursorDiskKV` 存在但指定 composer 不存在时返回 `source_unavailable`，不静默回退或编造；JSONL 回退仅在全局库不可用或不存在时使用，并明确标记 `source_layer="agent_transcripts_jsonl"`。

### 3.4 接手工作区与宿主集成
- `cursor_workspace` 与 `antigravity_workspace` 均要求真实项目源码；Git 仓库使用隔离 `git worktree`（`workspace_mode="isolated"`），非 Git 源码目录使用 `file_snapshot` 隔离复制；不修改原仓库 HEAD 与工作区状态。
- 接手报告固定披露：`workspace_only=true`、`native_session=false`、`session_injection="none"`、`full_agent_transfer=false`；交接后需在目标工具中新建对话继续。
- Cursor：
  - `.cursor/rules/agenttransfer-handoff.mdc` 使用标准 frontmatter（`description` / `globs` / `alwaysApply: true`）、受管标记段、`plan_id`、`AGENTTRANSFER_HANDOFF.md` 与历史索引相对路径，UTF-8 LF 且小于 2KB，不重复完整正文。
  - `.cursor/mcp.json` 先备份为 `.cursor/mcp.json.agenttransfer-backup-*`，保留用户其他 MCP servers，仅合并 `agenttransfer-passport`；写出 `.cursor/agenttransfer-mcp.json` 所有权 sidecar。
- Antigravity：
  - `.agents/rules/agenttransfer_handoff.md` 受管短引导；`GEMINI.md` 使用 `<!-- agenttransfer-switch-handoff:start/end -->` 写入一行 `@[AGENTTRANSFER_HANDOFF.md](AGENTTRANSFER_HANDOFF.md)` 引用并保留用户原有内容。
  - 工作区 `.agents/agenttransfer-mcp.json` 与 sidecar 写出；全局 `~/.gemini/config/mcp_config.json` 安全合并前备份 `mcp_config.json.agenttransfer-backup-*`，保留其他 servers；非本工具同名条目触发 `mcp_entry_exists` 且不改动原文件。
- 重接操作幂等刷新受管入口，不覆盖用户未提交的代码修改或用户规则内容。

### 3.5 前端与统一控制台升级
- 左侧栏“本机工具”展示五端探测结果：`Claude Code`、`Codex`、`Cursor`、`Antigravity`、`TRAE`；未检测到的端显示“未检测到”，已检测到显示会话数与最近活跃时间。
- “交出项目”来源标签顺序固定为：Claude Code、Codex、Cursor、Antigravity、TRAE、粘贴对话文本。
- “已过滤后台子代理”胶囊由 `#detach-filter-badge` 全局唯一渲染，`updateDetachFilterBadge` 严格按当前激活来源统计隐藏数；切换到 TRAE、粘贴文本或隐藏数为 0 时立即隐藏，修复原有串页问题。
- 目标卡片按开发书顺序 3×2 排列：TRAE 工作区、Claude Code、Cursor 工作区、Antigravity 工作区、Codex 新线程、仅导出材料；配合 `repeat(auto-fit, minmax(210px, 1fr))` 与桌面端宽度约束，1280×800 下 3 列×2 行完整展示。
- 目标切换联动“恢复后自动打开工作区”文案、主按钮文案、路径预览与提示说明；接手结果区新增 Cursor / Antigravity 打开工作区按钮与对应 MCP 检查/修复/移除入口。
- 统一控制台首页、会话、切换、隐私说明更新为五端文案，并新增 Cursor / Antigravity 来源标签与徽标颜色。

---

## 4. 测试与验收结果

### 4.1 新增 Phase 31 测试
所有测试均在临时目录使用合成夹具运行，不读取或写入真实用户数据。

| 测试文件 | 结果 | 覆盖重点 |
| --- | --- | --- |
| `tools/test_phase31_antigravity.py` | 6 tests, OK | 子代理/隐藏过滤计数、项目路径还原、`transcript_full` 回填、工具调用配对、脱敏、错误摘要、媒体摘要、单/多会话交出、源文件哈希前后零变化、8k 预算、规则短引导与不重复全文、Git 隔离 worktree、MCP 配置/备份/sidecar/全局配置/同名冲突、重接幂等、非 Git `file_snapshot`、六来源/六目标 DOM 与徽标静态断言、JS 语法检查。 |
| `tools/test_phase31_cursor.py` | 5 tests, OK | 只读范围查询与 `query_log` 红线审计、`checkpointId:*`/`agentKv:*` 不可读干扰行、`workspaceStorage` 中文项目路径映射、`fullConversationHeadersOnly` 顺序还原、标题优先级、空/归档隐藏、`toolFormerData` 审批与 `exit_code`、脱敏、缺失 composer 返回 `source_unavailable`、`detect_cursor` 诚实 `found=false` 与 JSONL 回退、单/双会话交出及源文件哈希零变化、`.cursor/rules/*.mdc` frontmatter/受管标记/大小、`.cursor/mcp.json` 保留既有 server/备份/sidecar/重接幂等/只删自有条目、同名外部条目保护、宿主 `passport_detach_env` 接口。 |

### 4.2 开发书核心回归（全部通过）
| 测试文件 | 结果 |
| --- | --- |
| `tools/test_zstd_backend.py` | Ran 12 tests, OK |
| `tools/test_s7_4_claude_agent_sessions.py` | Ran 7 tests, OK |
| `tools/test_phase20_trae_hooks.py` | Ran 15 tests, OK |
| `tools/test_phase26_reliability.py` | Ran 9 tests, OK |
| `tools/test_phase29_context_budget.py` | Ran 15 tests, OK |
| `tools/test_phase29_targets.py` | Ran 7 tests, OK |
| `tools/test_phase30_usability.py` | Ran 7 tests, OK |

### 4.3 额外兼容性回归（通过项）
| 测试文件 | 结果 |
| --- | --- |
| `tools/test_host_integrations.py` | Ran 13 tests, OK |
| `tools/test_phase22_console.py` | Ran 6 tests, OK |
| `tools/test_phase23_memory.py` | Ran 10 tests, OK |
| `tools/test_s7_1_sources_detect.py` | Ran 5 tests, OK |
| `tools/test_phase29_project_only.py` | Ran 4 tests, OK |

### 4.4 语法与静态检查
- `python -m py_compile` 全部新增与修改的 Python 模块：退出码 0。
- `node --check app/host/host.js`：退出码 0。
- `node --check app/host/console.js`：退出码 0。

### 4.5 旧兼容性测试观察（如实披露，未修改旧测试）
以下两个旧兼容性测试不在开发书指定的 7 个核心回归清单内，但本轮额外运行时各出现 1 项与既有基线/新能力扩展相关的断言失败。为遵守“不改旧测试预期、不破坏既有核心回归”的约束，未改动这两个测试文件，也未通过回退功能来迎合旧断言：
- `tools/test_phase21_unified_data.py`：11/12 通过；`test_01_schema_init_idempotent_and_defaults` 断言 schema `version==1`，而仓库既有 `unified_store.SCHEMA_VERSION` 已为 `2`（Phase 23 迁移基线），本阶段未修改该常量。
- `tools/test_phase24_switch.py`：5/6 通过；`test_dispatch_targets_and_validation` 断言非法目标错误详情中的 `allowed` 仅包含旧四目标，本阶段合法新增 `cursor_workspace` 与 `antigravity_workspace` 后该旧断言不再成立。

---

## 5. 本机只读探测与诚实边界说明

### 5.1 Antigravity 本机只读探测脱敏摘要
本机存在 Antigravity 数据目录（`%USERPROFILE%\.gemini\antigravity`，报告中统一脱敏为 `<user>`，不记录真实用户名、会话标题、预览、正文或私密内容）。通过 `antigravity_native.probe_antigravity()` 只读探针获得汇总字段如下：

- `found=true`、`available=true`
- 默认扫描上限 200 条（会话总数超过上限，仅统计最近 200 条）
- `session_count=200`、`visible_count=5`、`hidden_count=195`
- `hidden_by_reason={"workflow_agent": 195}`
- `system_prompt="missing"`

报告仅记录上述脱敏汇总计数，未保存任何本机会话原文或真实路径信息。完整双向行为通过 `tools/test_phase31_antigravity.py` 的合成真实结构夹具回归验证。

### 5.2 Cursor 未安装真机客户端的诚实边界
本机未检测到 Cursor 桌面端数据目录（`%APPDATA%\Cursor` 不存在）：`detect_cursor()` 返回 `found=false`、`global_storage_db_found=false`、`workspace_storage_found=false`、`transcript_count=0`、CLI 不可启动。因此：

- 本阶段 **Cursor 仅经合成真表结构夹具回归通过，待安装真机 Cursor 客户端做界面级复核**。
- 未伪造任何 Cursor 真机实测记录；合成了真实表结构的 `cursorDiskKV` / `ItemTable` / `workspace.json` / `agent-transcripts` 样本覆盖核心读取、过滤、脱敏、交出与接手链路。
- 安装真机 Cursor 客户端后建议复核：真实客户端的 `workspaceStorage` 工作区标题字段、不同版本气泡字段差异、CLI transcript 目录布局以及“在 Cursor 中打开工作区”按钮的实际宿主唤起表现。
