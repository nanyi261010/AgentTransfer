# 第三十一阶段：Antigravity（反重力）与 Cursor 五端互通开发书（v1.1.0）

- **阶段**：31（v1.1.0 核心能力升级）
- **状态**：开发书，待执行
- **核心目标**：新增 **Antigravity（Google 反重力）** 与 **Cursor** 的本地只读会话交出（`detach`）及隔离工作区接手（`attach`），将 AgentTransfer 从三端（Codex / Claude Code / TRAE）升级为 **五端互通（Claude Code ↔ Codex ↔ Cursor ↔ Antigravity ↔ TRAE）**，并顺手修复来源标签页“已过滤子代理”徽标串页等 UI 细节。

---

## 1. 硬约束（必须逐条遵守，违反任一条视为未通过）

1. **零第三方依赖**：全程仅使用 Python 3.10+ 标准库（`sqlite3`、`json`、`pathlib`、`urllib.parse`、`hashlib` 等），严禁引入任何 `pip` 第三方包。
2. **源存储 100% 只读，严禁大库整库拷贝与全表扫描**：
   - Cursor 的 `globalStorage/state.vscdb` 在重度用户机器上常达 **10GB–50GB**。**严禁**将其整库复制到临时目录，**严禁**对 `cursorDiskKV` 执行无索引全表扫描或 `LIKE '%...%'`；必须使用 `sqlite3.connect("file:...?mode=ro", uri=True)` 并严格使用主键文本范围查询（如 `WHERE key >= 'composerData:' AND key < 'composerData;'` 与 `WHERE key >= ? AND key < ?`）。
   - Antigravity 的 `conversation_summaries.db` 同样优先通过 `?mode=ro` 只读打开（仅在极少数 Windows 文件锁报错且文件体积 `< 64MB` 时允许复制临时只读快照）；任何操作前后不得修改 `~/.gemini/antigravity` 或 `%APPDATA%\Cursor` 下的任何字节。
3. **工程诚实与保真度披露（不伪造、不脑补）**：
   - `full_agent_transfer` 恒为 `false`；不宣称“恢复原宿主原生聊天窗口”。
   - 宿主未记录的 `system_prompt` 统一标 `missing`；环境变量只记变量名（`names_only`），落盘前走 `reliability.py` / 既有确定性脱敏。
   - **真机与夹具区分披露**：开发机上若存在真实的 `~/.gemini/antigravity`，只读探针可做本机结构核验（报告中严禁写入用户真实私密正文或机器用户名绝对路径，统一脱敏为 `<user>`）；若开发机未安装 Cursor（`%APPDATA%\Cursor` 不存在），`detect()` 必须诚实返回 `found=false`，自动化测试通过构造真实表结构的合成 SQLite/JSONL 夹具覆盖，阶段报告如实标注“Cursor 经合成真表结构夹具回归通过，待安装真机客户端做界面级复核”，**严禁伪造真机实测记录**。
4. **单一启动正文与 8k 预算复用**：
   - 两个新接手目标（`antigravity_workspace`、`cursor_workspace`）必须完整接入第二十九阶段的统一上下文预算器 `context_filter.py`（`agenttransfer.context-plan.v1`，默认 `8,000 tokens` + `1.25x` 安全余量）与 `history/index.json` 分段归档。
   - 工作区根目录只写一份启动正文 `AGENTTRANSFER_HANDOFF.md`；宿主的规则文件（`.agents/rules/...`、`GEMINI.md`、`.cursor/rules/*.mdc`）只写受管短引导与相对路径引用，**绝不把完整交接正文重复写第二遍**。
5. **既有回归零破坏**：
   - 现有的核心回归套件（`test_zstd_backend.py`、`test_s7_4_claude_agent_sessions.py`、`test_phase20_trae_hooks.py`、`test_phase26_reliability.py`、`test_phase29_context_budget.py`、`test_phase29_targets.py`、`test_phase30_usability.py`）必须保持 **100% 全绿通过**。

---

## 2. Schema 契约扩展

修改 `schema/agentpassport.v0.schema.json`：
- 将 `$defs.sourceRef.properties.kind.enum` 从：
  `["legacy", "codex", "trae", "claude", "manual"]`
  扩展为：
  `["legacy", "codex", "trae", "claude", "antigravity", "cursor", "manual"]`
- 同步更新 `tools/mini_schema.py` 或 `tools/passport_common.py` 中若存在的来源类型硬编码白名单（排查所有 `("codex", "claude", "trae"` 元组并纳入 `"antigravity", "cursor"`）。

---

## 3. 模块一：Antigravity（反重力）双向适配

新建 `tools/antigravity_native.py`，并接入 `passport.py`、`source_adapters.py`、`attach_dispatch.py`、`host_integrations.py`。

### 3.1 本地存储真实结构（已核实规范）

1. **根目录发现优先级**：
   - 显式参数 `--antigravity-home` → 环境变量 `ANTIGRAVITY_HOME` → 默认 `Path.home() / ".gemini" / "antigravity"`。
2. **会话索引库 `<home>/conversation_summaries.db`（SQLite）**：
   - 主表 `conversation_summaries` 关键列：
     - `conversation_id` (`TEXT PRIMARY KEY`)
     - `title` (`TEXT`)、`preview` (`TEXT`)
     - `step_count` (`INTEGER`)、`last_modified_time` (`DATETIME/TEXT`)、`last_user_input_time` (`DATETIME/TEXT`)
     - `workspace_uris` (`TEXT`：可能为空字符串、单个 `file:///...` URI、换行分隔或 JSON 数组形式的多个 URI)
     - `status` (`TEXT`)、`source` (`TEXT`)、`project_id` (`TEXT`)
     - `agent_name` (`TEXT`：**注意**：后台工作流子代理如 `research` 等往往 `nesting_depth == 0` 且 `parent_conversation_id == ""`，但 `agent_name != ""` 且 `title == ""`！)
     - `parent_conversation_id` (`TEXT`)、`nesting_depth` (`INTEGER`)、`killed` (`NUMERIC`)
   - 辅助父子关系表 `conversation_parents(conversation_id, parent_id)`（若存在则读取）。
   - 辅助全文表 `conversations_fts`（可选回退读取 `chunk_index = 0` 行的 `workspace`、`project`、`archived` 字段；查询失败时不阻断主流程）。
   - **回退扫描**：若 `conversation_summaries.db` 不存在但 `<home>/brain/*/ .system_generated/logs/transcript.jsonl` 存在，可按目录枚举会话并标记 `summary_db_missing`。
3. **后台子代理与噪音会话隐藏判定（核心去噪规则）**：
   一条记录满足以下**任一条件**即判定为后台子代理/隐藏记录（`visible = False`，默认不展示在主列表，计入该来源的 `hidden_count`）：
   - `int(nesting_depth or 0) > 0`
   - `bool((parent_conversation_id or "").strip())`
   - `conversation_id in parent_table_ids`
   - `bool((agent_name or "").strip())`（过滤 `run_workflow` 派生的 `research` / `browser` 等隐藏工作流代理）
   - `bool(killed)` 或 `bool(fts_archived)`
   - `step_count <= 0` 且对应的 `transcript.jsonl` 不存在或为空
4. **项目路径还原与分组**：
   - 将 `workspace_uris`（以及 `conversations_fts.workspace` 回退）中的 `file:///` URI 按标准 URL 解码还原为本地绝对路径（处理 Windows `/c:/...` 或 `/D:/...` 盘符前缀与 `%xx` 中文编码），通过 `passport_common.resolve_project_root` 归一化项目根路径与项目名。
   - 同一真实项目根目录下的多个可见会话归为同一项目分组，支持单选与**同项目多会话按时间合并交出**（与 Claude/Codex 行为对齐）；无关联工作区的纯对话归入“未关联项目”（可在统一控制台会话中心手动关联真实项目）。
5. **会话日志解析 `<home>/brain/<conversation_id>/.system_generated/logs/transcript.jsonl`**：
   - 同目录若存在 `transcript_full.jsonl`：当 `transcript.jsonl` 某行包含非空 `truncated_fields` 时，按 `step_index` 懒加载查找 `transcript_full.jsonl` 对应行回填完整字段。
   - 步骤类型映射规则：
     - `source == "USER_EXPLICIT"` 且 `type == "USER_INPUT"` → `role = "user"`，提取 `content`、`created_at`、`step_index`；若含 `media` 数组，仅记录媒体类型与文件名摘要，不打包本机媒体绝对路径或大文件。
     - `source == "MODEL"` 且 `type == "PLANNER_RESPONSE"` → `role = "assistant"`，提取可见回复 `content`（注意部分纯工具调用步骤 `content` 为 `None`）、`model`、`input_tokens` / `output_tokens`；若含 `tool_calls` 数组（每项 `{name, args}`），映射为标准 Passport 工具调用项；`thinking` 字段不拼入默认可见消息正文（避免撑爆 8k 启动预算）。
     - `source == "MODEL"` 且 `type == "GENERIC"` → 工具输出/执行回执（含 `content`、`status`、`exit_code`、`error`），与最近前序未闭合工具调用配对或作为工具结果证据保存（超长输出做摘要与长度保护）。
     - `source == "SYSTEM"`（`SYSTEM_MESSAGE` / `ERROR_MESSAGE`）→ 系统事件与后台任务通知，绝不映射为用户提问；错误事件可记入异常摘要。
   - 保真度声明：`identity: "source"`、`messages: "full"`（若存在缺文件或未知步骤标 `"partial"`）、`tool_calls: "full"`（或 `"partial"`）、`system_prompt: "missing"`、`runtime_env: "names_only"`。

### 3.2 接手目标：`antigravity_workspace`

在 `tools/attach_dispatch.py` 的 `TARGETS` 与 `TARGET_AUTOMATION` 中新增 `"antigravity_workspace"`（`requires_repo: True`）：

1. **隔离工作区恢复**：校验目标目录必须包含真实项目源码（`_require_repo`）；Git 仓库创建独立 `git worktree`，非 Git 源码目录执行 `file_snapshot` 隔离复制，绝不污染原仓库。
2. **启动入口写出（遵守 Antigravity 24KB 单规则上限与单一正文去重）**：
   - 工作区根目录写出受 8k 预算控制的 `AGENTTRANSFER_HANDOFF.md`；
   - 写出工作区规则文件 `.agents/rules/agenttransfer_handoff.md`（幂等覆盖本工具自有文件，带受管标记注释），内容仅包含简短接手引导、交接包 ID、计划指纹、指向根目录 `AGENTTRANSFER_HANDOFF.md` 与按需历史索引 `../materials/history/index.json` 的相对路径指引（总大小远低于 2 KB，绝不重复粘贴完整正文）；
   - 若工作区根目录已有 `GEMINI.md` 或无 `GEMINI.md`，可按与 `CLAUDE.md` 相同的受管标记段 `<!-- agenttransfer-switch-handoff:start/end -->` 在 `GEMINI.md` 写入一行 `@[AGENTTRANSFER_HANDOFF.md](AGENTTRANSFER_HANDOFF.md)` 轻量引用（保留用户原有内容，重接时原地刷新标记段）。
3. **MCP 配置与宿主唤起**：
   - 在工作区 `.agents/agenttransfer-mcp.json` 写出标准 MCP 配置片段与所有权 sidecar；并提供可选辅助函数将 `agenttransfer-passport` 条目安全合并登记至 `~/.gemini/config/mcp_config.json`（必须先备份 `mcp_config.json.agenttransfer-backup-*`、原子写入、保留用户其他全部 `mcpServers`，非本工具写入的同名项绝不覆盖，支持检查/修复/移除）；
   - 本机可执行文件探测：查找 `agy` / `agy.cmd` / `%LOCALAPPDATA%\Programs\Antigravity\Antigravity.exe` 等常见位置；支持“恢复后自动用 Antigravity 打开工作区”选项与结果区“在 Antigravity 中打开工作区”按钮（仅打开文件夹，明确说明不自动创建原生对话）。

---

## 4. 模块二：Cursor 双向适配

新建 `tools/cursor_native.py`，并接入 `passport.py`、`source_adapters.py`、`attach_dispatch.py`、`host_integrations.py`。

### 4.1 本地存储真实结构与高性能只读协议

1. **目录发现（跨平台）**：
   - 显式 `--cursor-home` / 环境变量 `CURSOR_USER_DIR` 优先；
   - 默认桌面 `User` 目录：
     - Windows: `%APPDATA%\Cursor\User`
     - macOS: `~/Library/Application Support/Cursor/User`
     - Linux: `~/.config/Cursor/User`
   - 辅助 CLI/Transcript 目录：`~/.cursor`（含 `~/.cursor/projects/*/agent-transcripts/`）。
2. **工作区与项目路径映射（`workspaceStorage`）**：
   - 扫描 `<User>/workspaceStorage/*/workspace.json`，解析 `"folder"` 字段（`file:///...` URI → 本地规范化项目路径）。
   - 只读打开同子目录 `state.vscdb` 的 `ItemTable`（若存在），读取 `key IN ('composer.composerData', 'workbench.panel.aichat.view.aichat.chatdata')` 的 JSON，提取 `allComposers` 中的 `composerId`（及工作区级标题/更新时间摘要），建立 `composer_id -> project_path` 映射表。
3. **全局会话与气泡只读提取（`<User>/globalStorage/state.vscdb` → `cursorDiskKV` 表）**：
   - **索引范围查询（红线级性能要求）**：
     - 枚举会话头：`SELECT key, value FROM cursorDiskKV WHERE key >= 'composerData:' AND key < 'composerData;'`
     - 读取指定会话气泡：`SELECT key, value FROM cursorDiskKV WHERE key >= ? AND key < ?`（参数为 `f"bubbleId:{cid}:"` 与 `f"bubbleId:{cid};"`）
     - **严禁**查询 `agentKv:*` 或 `checkpointId:*` 等数十 GB 的快照键族！
   - **字段兼容解析**：
     - 会话标题优先级：`composer.get("name")` → 工作区摘要 `name` → 首条用户气泡前 24 字截断 → `"未命名会话"`；
     - 气泡顺序：优先按 `composer.get("fullConversationHeadersOnly")` 数组中的 `bubbleId` 顺序组装；若旧版无该数组但有内联 `composer.get("conversation")` 列表，则直接读取内联列表；若两者皆无，则按查询出的该会话气泡 `createdAt` / 键序回退排列；
     - 单个气泡解析：`type == 1`（或 `role == "user"`）映射为用户消息，取 `text` 或 `rawText`；`type == 2`（或 `role == "assistant"`）映射为助手消息，取 `text` 或 `rawText`、`tokenCount`、`relevantFiles`；
     - 工具调用与审批映射：若气泡含非空 `toolFormerData`（字典或 JSON 字符串），提取工具名 `name`、参数 `params`、结果 `result` 及逐次审批决策 `userDecision`（如 `"accepted"` / `"rejected"`），映射为标准 Passport 工具调用与 `approvals` 记录！
   - **噪音过滤**：无任何有效用户/助手文本且无工具调用的空壳 `composerData`（或已标记归档/空的草稿框）默认标记 `visible = False`，计入 Cursor 来源的 `hidden_count`。
   - **JSONL 双保险回退**：若 `globalStorage/state.vscdb` 不存在，但 `~/.cursor/projects/*/agent-transcripts/` 下存在 `<id>.jsonl` 或 `<id>/<id>.jsonl`，支持只读解析其中的用户/助手消息，并在保真度中诚实标注 `source_layer: "agent_transcripts_jsonl"`。

### 4.2 接手目标：`cursor_workspace`

在 `tools/attach_dispatch.py` 中新增 `"cursor_workspace"`（`requires_repo: True`）：

1. **隔离工作区恢复**：校验真实项目源码目录，优先创建独立 `git worktree`（非 Git 走 `file_snapshot`）。
2. **Cursor 原生规则与启动入口**：
   - 工作区根目录写出单一启动正文 `AGENTTRANSFER_HANDOFF.md`；
   - 写出 `.cursor/rules/agenttransfer-handoff.mdc`（UTF-8 LF），采用标准 MDC 头：
     ```markdown
     ---
     description: AgentTransfer 跨工具接手上下文与项目约束引导
     globs:
     alwaysApply: true
     ---
     <!-- agenttransfer-switch-handoff:start -->
     ...（简短接手说明、计划指纹、优先阅读根目录 `AGENTTRANSFER_HANDOFF.md`，历史细节通过 `agenttransfer-passport` MCP 或 `../materials/history/index.json` 按需检索）...
     <!-- agenttransfer-switch-handoff:end -->
     ```
3. **项目级 `.cursor/mcp.json` 自动挂载与安全备份**：
   - 在 `tools/host_integrations.py` 中扩展与 `configure_trae_mcp` 对称的 `configure_cursor_mcp` / `inspect_cursor_mcp` / `repair_cursor_mcp` / `remove_cursor_mcp`：
   - 修改工作区 `.cursor/mcp.json` 前先备份 `.cursor/mcp.json.agenttransfer-backup-*`，写出 `.cursor/agenttransfer-mcp.json` 所有权 sidecar，保留其他既有 MCP servers，同名但非本工具写入的条目绝不覆盖；默认检查仅做结构校验，不执行未知外部程序。
4. **宿主打开支持**：探测本机 `cursor` / `Cursor.exe`（如 `%LOCALAPPDATA%\Programs\cursor\Cursor.exe` 或 `PATH`），支持恢复后可选打开工作区文件夹及结果区“在 Cursor 中打开工作区”按钮。

---

## 5. 前端工作台与统一控制台界面升级

同步更新 `app/host/index.html`、`app/host/host.js`、`app/host/host.css` 以及统一控制台 `app/host/console.html`、`app/host/console.js`、`tools/unified_console.py`：

1. **左侧栏「本机工具」状态区**：
   - 展示五端本机探测状态：`Claude Code`、`Codex`、`Cursor`、`Antigravity`、`TRAE`（未安装的端清爽显示“未检测到”，已安装的显示可见会话数与最近活跃时间，不报错崩溃）。
2. **「交出项目」来源切换栏**：
   - 标签顺序：`Claude Code` | `Codex` | `Cursor` | `Antigravity` | `TRAE` | `粘贴对话文本`。
   - **顺手修复既有串页 Bug**：右上角的 `已过滤 N 条后台子代理` 胶囊必须**严格绑定当前激活的来源标签页**——切换到 Codex 显示 Codex 的隐藏数，切换到 Antigravity 显示 Antigravity 的隐藏数，切换到 TRAE / 粘贴文本或隐藏数为 `0` 时隐藏该胶囊，绝不再把 Codex 的计数串到 TRAE 页签上！
3. **「接手项目 → ② 目标工具」3×2 网格**：
   - 将原 2×2 目标卡片平滑扩展为 **3 列 × 2 行**（窄屏自动折行 `repeat(auto-fit, minmax(210px, 1fr))`，确保 1280×800 常见窗口下 6 张卡片完整可见、零横向溢出裁切）：
     1. `TRAE 工作区`
     2. `Claude Code`
     3. `Cursor 工作区`
     4. `Antigravity 工作区`
     5. `Codex 新线程`
     6. `仅导出材料`
   - 选中不同目标工具时，下方的“恢复后自动用 <工具名> 打开工作区”复选框与底部主按钮文案（如 `生成 Cursor 工作区` / `生成 Antigravity 工作区`）以及「将创建到哪里」预览说明动态联动更新。

---

## 6. 测试与验收交付清单

1. **新增 `tools/test_phase31_antigravity.py`**：
   - 在临时目录构造完整真实的 `conversation_summaries.db`（含主会话、`nesting_depth > 0` 子会话、`agent_name="research"` 无父工作流代理、`killed=1` 会话、`file:///` 中文路径工作区）与 `brain/<id>/.system_generated/logs/transcript.jsonl` + `transcript_full.jsonl`；
   - 验证：子代理过滤计数准确、截断步骤从 `transcript_full.jsonl` 回填成功、工具调用与输出配对正确、同项目多会话合并交出通过、敏感 Token `sk-...` 被脱敏、源文件哈希前后零变化；
   - 验证 `antigravity_workspace` 挂载：隔离 `git worktree` 创建成功、`AGENTTRANSFER_HANDOFF.md` 受 8k 预算约束、`.agents/rules/agenttransfer_handoff.md` 存在且不重复携带第二份全文、重接幂等不覆盖用户未提交改动。
2. **新增 `tools/test_phase31_cursor.py`**：
   - 在临时目录构造真实的 `globalStorage/state.vscdb`（`cursorDiskKV` 含 `composerData:*`、`bubbleId:*:*`、`toolFormerData` 审批与干扰性的 `checkpointId:*` / `agentKv:*` 行）+ `workspaceStorage/<hash>/workspace.json` & `state.vscdb` + `agent-transcripts/*.jsonl` 回退样本；
   - 验证：不读取/不触碰 `checkpointId:*` 与 `agentKv:*`、项目路径正确映射、气泡按 `fullConversationHeadersOnly` 顺序还原、空会话自动过滤、源文件只读零修改；
   - 验证 `cursor_workspace` 挂载：`.cursor/rules/agenttransfer-handoff.mdc` frontmatter 与受管标记合法、`.cursor/mcp.json` 保留用户既有其他 MCP server 且备份与 sidecar 齐全、移除操作只删自有条目。
3. **前端可用性与防回归校验**：
   - 新增 UI 静态与接口联合断言：确认 6 个来源标签与 6 张目标卡片 DOM 齐全、各来源“已过滤子代理”徽标切换不串页、JS 语法检查 `node --check app/host/host.js` 与 `node --check app/host/console.js` 零报错。
   - 运行既有核心回归 + 新增 Phase 31 测试，确保全部 `OK`。
4. **交付阶段报告**：
   - 写出 `docs/第三十一阶段Antigravity与Cursor五端互通报告.md`，如实记录修改文件清单、测试通过项、本机 Antigravity 只读探测脱敏摘要（严禁带本机用户名或私密会话文本）及未在真机安装 Cursor 客户端的诚实边界说明。
