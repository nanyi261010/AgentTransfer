# 第二十四阶段 本机 AI 一键切换报告

- 阶段：24
- 阶段状态：**验证通过**（单元测试 6 项通过、真实三来源验收 53/53、Chrome 界面验收 11/11）
- 当前代码版本：0.9.11（本阶段未升版、未打包；是否升版由后续发布验收决定）
- 依据：[AgentTransfer-V1.0-Vibe-Coding开发书.md](AgentTransfer-V1.0-Vibe-Coding开发书.md) §9.1 界面、§9.3 降级、§9.4 现有后端问题、§13 第二十四阶段

## 1. 本阶段目标

按开发书第二十四阶段任务：

1. 增加来源与目标选择。
2. 完善目标分发。
3. 接入 Claude 工作区。
4. 接入 Codex 新线程实验能力。
5. 接入 TRAE 工作区及 MCP。
6. 研究 TRAE Hooks 一次性上下文注入。
7. 实现失败降级。
8. 迁移结果展示。

通过标准：**六种跨工具方向均能完成可验证的上下文交接，明确标注各方向自动化程度，失败时给出可执行降级方案。**

## 2. 实际完成内容

### 2.1 明确拆分目标分发并修复宿主 passport/attach

新增 `tools/attach_dispatch.py`，作为宿主与本机切换引擎共用的目标分发层：

- 四个合法目标：`generic`、`trae_workspace`、`claude_workspace`、`codex_thread`。
- 每个目标独立校验参数并调用对应真实实现，不再把非 `generic` 目标统一送进 TRAE 工作区逻辑：
  - `generic`：校验 `out`，调用 `attach_generic` 生成材料目录。
  - `trae_workspace`：校验 `repo`、`workspace_root`，调用 `attach_trae_workspace`，按需调用 `host_integrations.configure_trae_mcp` 合并 `.trae/mcp.json`。
  - `claude_workspace`：校验 `repo`、`workspace_root`，调用 `attach_claude_workspace`，MCP 状态由 Claude CLI 真实探测决定。
  - `codex_thread`：校验 `repo`、`dry_run`、`timeout`，调用 `attach_codex_thread` 走 Codex app-server 实验线程。
- 错误使用明确错误码：`bad_target`（附允许目标列表）、`bad_request`（缺失 repo/out、布尔或数值类型错误）、`not_directory` 等。
- `tools/agenttransfer_host.py` 的 `passport_attach()` 改为调用统一分发层，校验 `open`、`dry_run`、`timeout`、`claude_bin`、`codex_bin`、`codex_home` 等独立参数，并记录对应目录。

### 2.2 新增本机 AI 一键切换引擎

新增 `tools/switch_engine.py`，实现完整的一键切换闭环：

- **选项与范围**：`get_switch_options()` 返回项目、三个来源、来源会话分组、三个目标能力、六种方向自动化说明、上下文模式与 TRAE Hooks 研究能力。
- **预览**：`preview_switch()` 只读校验项目/来源/目标/会话，汇总会话与消息数、开发记忆计数、上下文 Token 估算、目标仓库 Git 状态、主方案/降级方案与提示；不修改仓库、不创建线程、不写目标配置。
- **从统一数据构建有效 Agent Passport**：
  - 从统一数据库读取所选来源会话消息，生成符合 schema 的 `manifest.json`、`agent.json`、`session/turns.jsonl`；
  - 从 `dev_memory` 投影项目开发记忆到 `memory/task.json`、`memory/decisions.json`、`memory/evidence.json` 与 `project/switch.md`；
  - 从目标仓库捕获当前代码现场快照到 `runtime/git/`，使隔离工作树能恢复当前任务现场；
  - 明确写入保真度边界：不迁出统一数据库未索引的工具调用轨迹、审批、系统提示词与模型身份；
  - 生成后执行 `validate_passport` 校验与 checksum 验证。
- **六种方向与自动化标注**：
  - 目标 Claude：主方案 `claude_workspace`（隔离 Git 工作树 + 交接材料 + `CLAUDE.md` 入口）。
  - 目标 TRAE：主方案 `trae_workspace` + MCP（`trae_workspace_mcp`，隔离工作树 + `.trae/mcp.json` + `.trae/rules/agenttransfer_handoff.md` + `AGENTTRANSFER_HANDOFF.md`）。
  - 目标 Codex：主方案 `experimental_codex_thread`（Codex app-server 新建线程并注入 Passport 历史）；可显式选择不启用实验新线程（按要求仅生成材料）或主方案失败时自动降级为 `generic_materials`。
  - 所有方向在预览、界面与结果中同时显示 `automation_level` 机器码与中文 `automation_label`。
- **失败降级**：每个目标都有可执行降级目标 `generic`；降级时写入 `AGENTTRANSFER_HANDOFF.md`、`AGENTS.md`（Codex 目标），结果状态为 `degraded` 并给出 `fallback_reason` 与 `primary_error`，不把材料目录谎报为目标线程/工作区已创建。
- **TRAE 工作区 + MCP**：调用真实 `configure_trae_mcp` 合并项目级 `.trae/mcp.json`；若 MCP 配置失败但工作区成功，状态为 `degraded`、自动化降为 `trae_workspace` 并记录 `trae_mcp_config_failed`。
- **可验证交接材料**：每个方向都会把完整交接上下文写入目标工作区/材料目录的 `AGENTTRANSFER_HANDOFF.md` 与审计目录 `context/SWITCH_HANDOFF.md`，记录文件角色、字符数与 SHA-256，并校验真实会话片段出现在交接文本中。
- **迁移记录**：每次切换（成功、降级、失败）写入统一数据库 `transfers`，`kind="switch_tool"`、`kind_label="跨工具一键切换"`，记录方向、自动化级别、降级原因、路径与上下文统计；`switch-result.json` 在补齐 `transfer_id` 后回写。
- **API 与服务**：`unified_console.ConsoleService` 增加 `switch_options`、`switch_preview`、`switch_run`；宿主增加路由：
  - `unified/switch-options`
  - `unified/switch-preview`
  - `unified/switch-run`

### 2.3 TRAE Hooks 一次性上下文注入研究与实现

依据 TRAE 官方 Hooks 文档（[Hook 配置详解](https://docs.trae.cn/ide_hook-configuration-reference?lang=zh)、[通过 Hook 实现自动化](https://docs.trae.cn/ide_automate-actions-with-hooks?lang=zh)）确认：

- `SessionStart` 和 `UserPromptSubmit` 支持在标准输出返回 JSON：
  ```json
  {
    "hookSpecificOutput": {
      "hookEventName": "SessionStart",
      "additionalContext": "..."
    }
  }
  ```
- 项目级 Hook 配置位于 `.trae/hooks.json`，需用户在 TRAE 中信任工作区目录并启用项目 Hooks。

在 `tools/trae_hooks.py` 中实现可选的一次性注入机制：

- 采集数据库新增 `hook_once_context` 表，记录事件类型、工作区、可选会话绑定、开关 ID、上下文哈希、字符数、创建/消费时间、消费事件 ID。
- `arm_once_context()` / CLI `arm-context`：预备一条待注入上下文，仅接受 `SessionStart` 或 `UserPromptSubmit`，限制最大字符数并校验工作区存在。
- `list_once_context()` / CLI `once-list`：查看 armed / consumed 状态。
- 采集器 `collect` 在事件入库的同一 SQLite 事务内原子匹配并消费待注入上下文：
  - 仅匹配事件类型一致；
  - 绑定工作区匹配（支持工作区根目录或其子目录）；若预备时指定会话 ID 则还需会话匹配；
  - 消费后将 `context_text` 清空，只保留哈希与审计字段；
  - 首次匹配事件向 stdout 输出 TRAE 约定 JSON 并返回 0；之后同一工作区再次触发不会重复输出；
  - 无待注入上下文时仍保持原有“静默采集、始终退出 0”行为。
- 切换引擎在目标 TRAE 且用户勾选“预备一次性 Hooks 注入”时：
  - 在隔离工作树写入项目级 `.trae/hooks.json`（仅隔离工作树，不修改用户全局配置）；
  - 预备 `SessionStart` 一次性上下文并返回 armed 状态、待注入 ID、hooks DB 与信任提示。
- 如工作区缺失或上下文超限，注入失败会记录 `trae_hooks_arm_failed`，不伪造成功。

### 2.4 控制台任务迁移页升级

`app/host/console.html`、`console.css`、`console.js` 在保留原有“导出选中上下文”“原有迁移工作台”“当前工具连接”基础上，新增“跨工具一键切换”工作区：

- 控件：项目、来源工具、目标 AI、上下文模式、Token 上限、来源会话多选列表、启用 Codex 实验新线程、TRAE 预备一次性 Hooks 注入。
- 交互：
  - 选择项目/来源后自动加载对应来源会话并默认勾选最近会话；
  - 目标选项自动禁用与来源相同的工具；
  - 实时显示项目仓库路径、方向主方案/降级方案、估算方法；
  - “预览迁移内容”展示会话/消息、开发记忆计数、Token 估算、主方案/降级方案、Git 状态、提示与主要需求；
  - “开始一键切换”展示结果：成功/成功（已降级）状态胶囊、方向、自动化级别与中文说明、目标分发、是否降级/原因、Passport ID/消息数/校验、Token、TRAE Hooks 状态、迁移记录 ID、工作区/交接材料/降级目录/交接文件/Passport 路径、已写入上下文文件清单、提示与降级记录、边界说明；
  - 兼容“最近迁移”历史中的 `switch_tool` 记录展示。

## 3. 修改/新增文件

| 文件 | 变更 | 原因 |
| --- | --- | --- |
| `tools/attach_dispatch.py` | 新增 | 按目标拆分 attach 分发、参数校验与真实能力调用 |
| `tools/switch_engine.py` | 新增 | 一键切换选项、预览、Passport 构建、六方向执行、降级、结果与记录 |
| `tools/trae_hooks.py` | 修改 | 增加一次性 Hooks 上下文预备、原子消费、标准输出注入、CLI 与表结构 |
| `tools/agenttransfer_host.py` | 修改 | 修复 `passport_attach` 目标分发，增加 `unified/switch-*` 路由与参数校验 |
| `tools/unified_console.py` | 修改 | 增加 `switch_options/switch_preview/switch_run` 服务、迁移记录种类与结果回写 |
| `app/host/console.html` | 修改 | 增加跨工具一键切换表单、预览与结果区域 |
| `app/host/console.css` | 修改 | 增加切换表单、会话列表、结果卡片样式与响应式布局 |
| `app/host/console.js` | 修改 | 增加切换选项加载、预览、执行、结果渲染与交互绑定 |
| `tools/test_phase24_switch.py` | 新增 | 第二十四阶段 6 项单元/集成/API/UI 标记测试 |
| `tools/phase24_verify.py` | 新增 | 真实三来源数据六方向、Hooks、降级与 Codex 新线程验收脚本 |
| `tools/phase24_ui_accept.py` | 新增 | Chrome Headless（CDP）界面验收脚本与真实数据预览冒烟 |
| `docs/第二十四阶段本机AI一键切换报告.md` | 新增 | 本报告 |
| `dist/phase24/*` | 新增（证据） | 真实验收库、验收 JSON、测试日志、截图与运行产物 |

未修改冻结测试、`data/reservations.json`、`dist/phase20/lab/hook-lab-project`；未修改版本号；未打包发布；未使用真实模型或外部凭证。

## 4. 验收结果

### 4.1 单元与集成测试

```powershell
python tools\test_phase24_switch.py -v
```

实际结果：`Ran 6 tests in 81.257s` / `OK`（日志：[test-phase24.log](../dist/phase24/test-phase24.log)）。

覆盖内容：

- `test_dispatch_targets_and_validation`：`generic`、`trae_workspace`、`claude_workspace`、`codex_thread` 独立分发与参数校验，Codex dry-run 计划。
- `test_six_directions_context_handoff_and_levels`：六种跨工具方向上下文交接、Passport 校验、TRAE 工作区与 MCP、Claude 工作区、Codex 材料降级、目标入口文件与真实会话标记。
- `test_codex_native_success_mock_and_failure_degradation`：Codex 原生线程成功路径、无效 Codex 二进制自动降级、非 Git 仓库自动降级、TRAE MCP 配置失败降级。
- `test_trae_hooks_once_injection_and_switch_integration`：Hooks 一次性注入、工作区绑定、错误工作区不消费、首次注入后清空、二次无输出、UserPromptSubmit 事件、切换自动写入项目 Hooks 与 armed 上下文。
- `test_validation_errors`：无效来源/目标、同工具、空/不存在/来源不匹配会话、上下文模式、Token 上限与布尔类型错误。
- `test_switch_api_routes_and_console_ui_markers`：真实 HTTP 路由、控制台 HTML/JS/CSS 标记、迁移记录、宿主 `passport/attach` 目标分发修复与错误码。

### 4.2 真实三来源数据后端验收

```powershell
python tools\phase24_verify.py
```

实际结果：**53/53 项通过**（证据：[phase24-verification.json](../dist/phase24/phase24-verification.json)、数据库：[agenttransfer-phase24.db](../dist/phase24/agenttransfer-phase24.db)）。

真实来源扫描（只读）：

- Codex：21 个会话、449 条消息、934 次工具调用。
- Claude Code：17 个会话、553 条消息、431 次工具调用。
- TRAE：3 个会话、45 条消息、48 个事件（使用第二十阶段快照副本，源快照未修改）。
- 合计：41 个会话、1047 条消息、1365 次工具调用、48 个事件、3 个来源，扫描错误 0。

目标项目 `AgentTransfer`：

- 真实开发记忆提取：需求/约束/未决 52 条、决策 122 条、任务 78 条、证据 296 条。
- 所选真实来源会话：Codex 97 条消息、Claude 93 条消息、TRAE 40 条消息。

六种方向实测：

| 方向 | 状态 | 自动化级别 | 实际结果 | Passport turns | 真实片段进入交接材料 |
| --- | --- | --- | --- | --- | --- |
| Codex → Claude Code | success | `claude_workspace` | 隔离工作树 + `CLAUDE.md` 入口 + 交接文件 | 97 | 是 |
| Codex → TRAE | success | `trae_workspace_mcp` | 隔离工作树 + `.trae/mcp.json` + 规则 + 交接文件 + Hooks armed | 97 | 是 |
| Claude Code → Codex | success | `generic_materials`（按要求不启用实验线程） | 降级材料目录 + `AGENTS.md` + 交接文件 | 93 | 是 |
| Claude Code → TRAE | success | `trae_workspace_mcp` | 隔离工作树 + `.trae/mcp.json` + 规则 + 交接文件 + Hooks armed | 93 | 是 |
| TRAE → Codex | success | `generic_materials`（按要求不启用实验线程） | 降级材料目录 + `AGENTS.md` + 交接文件 | 40 | 是 |
| TRAE → Claude Code | success | `claude_workspace` | 隔离工作树 + `CLAUDE.md` 入口 + 交接文件 | 40 | 是 |

补充说明：

- 真实数据中目标为 Codex 的两个方向使用了显式“不启用实验新线程”选项，以最小暴露原则不把真实会话内容写入本机 Codex 线程；配置、Passport 校验、上下文片段、材料交接与迁移记录均通过验证。
- 目标为 Claude 的方向在隔离工作树成功创建并写入入口文件；本机未安装 Claude CLI，结果如实携带 `mcp_unverified` 警告，不伪造 MCP 已验证。

TRAE Hooks 一次性注入实测（真实数据）：

- Codex → TRAE 工作区成功预备 `SessionStart` 上下文（47,088 字符），并写入项目级 `.trae/hooks.json`。
- 通过真实 `tools/trae_hooks.py collect` 子进程发送匹配工作区的 `SessionStart` 事件：
  - 第一次退出 0，stdout 返回 `hookSpecificOutput.hookEventName="SessionStart"`，`additionalContext` 包含所选真实会话片段；
  - 第二次同一事件 stdout 为空；
  - 数据库中对应记录状态为 `consumed`，上下文正文已清空。
- 结果：`trae_hooks_once_injection_verified=true`。

失败降级实测（真实数据）：

| 场景 | 状态 | 降级原因 | 自动化级别 | 交接文件 |
| --- | --- | --- | --- | --- |
| Codex 实验线程二进制不可执行 | degraded | `codex_bin_not_executable` | `generic_materials` | 存在且含真实片段 |
| 目标仓库不是 Git 仓库 | degraded | `not_git_repo` | `generic_materials` | 存在且含真实片段 |

Codex 实验新线程真实执行验证：

- 使用独立的最小合成两消息夹具（不写入真实会话内容），本地真实 Codex 可执行程序执行成功：
  - 自动化级别：`experimental_codex_thread`；
  - 新建真实线程 ID：`01a28458-e506-70f1-90ca-09750c462be8`；
  - `thread/inject_items` 注入 2 条消息（`injected=2`，1 个批次）；
  - 回读为 `partial`（实验能力已知限制，不声称完整回读）；
  - 验收后通过 app-server `thread/delete` 删除该测试线程（`cleanup.deleted=true`），避免残留测试线程。

迁移记录与源保护：

- 统一数据库 `transfers` 共记录 8 条 `switch_tool` 记录（6 条六方向成功 + 2 条降级验证），状态集合 `success / degraded`。
- 验收前后 Codex / Claude 源文件、TRAE 原始快照与副本指纹无变化（`changed=[]`）。

### 4.3 Chrome 界面验收

```powershell
python tools\phase24_ui_accept.py
```

实际结果：**11/11 项通过**，无控制台错误与未捕获异常（证据：[ui-acceptance.json](../dist/phase24/ui-acceptance.json)）。

Part A：受控三来源夹具（真实 Git 仓库 + 4 个会话 / 12 条消息）界面闭环：

- 一键切换页面加载项目、三来源、三目标与上下文模式；默认自动选择最近来源会话，显示项目仓库、主方案/降级方案与 `local_char_estimate_v1`。
- 选择 Codex → TRAE 后，预览展示会话/消息、开发记忆、Token 估算、主方案“TRAE 工作区 + MCP 配置”与失败降级方案。
- 点击“开始一键切换”完成真实执行：
  - 结果状态“成功”，自动化级别 `trae_workspace_mcp`，迁移记录 ID `tr_77080eb92ae7`；
  - 隔离工作树生成 `AGENTTRANSFER_HANDOFF.md`（1,278 字符含真实来源标记）、`.trae/rules/agenttransfer_handoff.md`、`.trae/mcp.json`；
  - Hooks 状态 `armed`，界面真实触发本地 collector：首次返回 `SessionStart` 注入，第二次输出为空；
  - 迁移历史中记录为“跨工具一键切换”且与结果 `transfer_id` 一致。
- 切换来源为 Claude 时目标选项正确禁用 Claude；选择目标 Codex 并关闭“实验性新线程”后预览展示实验主方案与材料降级方案，执行结果展示 `generic_materials`、材料目录与 `AGENTS.md`。

Part B：真实数据 UI 冒烟（复制 Phase 24 真实验收库，仅预览不执行切换）：

- 选择真实项目 `AgentTransfer`（`prj_9cf9e5ebf14c`，仓库 `D:\Projects\AgentTransfer`）。
- 来源 Codex 共 3 个会话、自动选中 1 个；选择 Codex → Claude Code 后预览展示：
  - 1 个会话 / 20 条消息；
  - 开发记忆需求 52、决策 122、任务 78、冲突 0；
  - 上下文估算 37,669 Token；
  - 仓库为 Git 就绪，检测到 47 项未提交变更将进入快照，并显示对应提示；
  - 主方案 `claude_workspace`、失败降级 `generic_materials`。
- 无控制台错误。

截图证据（`dist/phase24/ui-check/screenshots/`）：

- [01 一键切换预览（Codex → TRAE）](../dist/phase24/ui-check/screenshots/01-switch-preview.png)
- [02 一键切换结果（TRAE 工作区 + MCP + Hooks armed）](../dist/phase24/ui-check/screenshots/02-switch-trae-result.png)
- [03 Codex 不启用新线程的材料降级结果](../dist/phase24/ui-check/screenshots/03-switch-codex-materials.png)
- [04 真实数据切换预览（AgentTransfer）](../dist/phase24/ui-check/screenshots/04-real-switch-preview.png)

### 4.4 回归测试

| 回归范围 | 测试文件 | 结果 | 日志 |
| --- | --- | --- | --- |
| 第二十四阶段 | `test_phase24_switch.py` | `Ran 6 tests` / `OK` | [test-phase24.log](../dist/phase24/test-phase24.log) |
| TRAE Hooks | `test_phase20_trae_hooks.py` | `Ran 15 tests` / `OK` | [regression-phase20_trae_hooks.log](../dist/phase24/regression-phase20_trae_hooks.log) |
| 桌面控制台 | `test_phase22_console.py` | `Ran 6 tests` / `OK` | [regression-phase22_console.log](../dist/phase24/regression-phase22_console.log) |
| 开发记忆 | `test_phase23_memory.py` | `Ran 10 tests` / `OK` | [regression-phase23_memory.log](../dist/phase24/regression-phase23_memory.log) |
| 统一数据层 | `test_phase21_unified_data.py` | `Ran 12 tests` / 11 通过、1 项既有 schema 版本硬编码断言差异 | [regression-phase21_unified_data.log](../dist/phase24/regression-phase21_unified_data.log) |
| 桌面迁出 | `test_phase17_desktop_detach.py` | `Ran 9 tests` / `OK` | [regression-phase17_desktop_detach.log](../dist/phase24/regression-phase17_desktop_detach.log) |
| 宿主基础 | `test_phase6_host.py` | `Ran 6 tests` / `OK` | [regression-phase6_host.log](../dist/phase24/regression-phase6_host.log) |
| Passport 宿主 | `test_phase9_passport_s7.py` | `Ran 6 tests` / `OK` | [regression-phase9_passport_s7.log](../dist/phase24/regression-phase9_passport_s7.log) |
| 宿主集成 | `test_host_integrations.py` | `Ran 13 tests` / `OK` | [regression-host_integrations.log](../dist/phase24/regression-host_integrations.log) |
| 草稿提取 | `test_draft_extract.py` | `Ran 9 tests` / `OK` | [regression-draft_extract.log](../dist/phase24/regression-draft_extract.log) |
| 视觉静态 | `test_s7_3_visual.py` | `Ran 4 tests` / `OK` | [regression-s7_3_visual.log](../dist/phase24/regression-s7_3_visual.log) |

`test_phase21_unified_data.py` 中旧 schema 版本硬编码断言仍因第二十三阶段按要求升级到 v2 失败，该既有测试未修改，其余 11 项通过；本阶段修改未引入新的回归失败。

## 5. 用户验收操作步骤

### 5.1 自动验收（推荐先执行）

```powershell
python tools\test_phase24_switch.py -v
python tools\phase24_verify.py
python tools\phase24_ui_accept.py
```

预期：

- 单元/API 测试 6 项通过（包含一次真实 Codex app-server dry-run 计划或本机 codex 可用性检测）。
- 真实验收 53/53 项通过，输出“Phase 24 真实验收：通过（53/53 项）”，更新 `dist/phase24/phase24-verification.json`；本机无可用 Codex 或认证失败时，原生线程项会按真实失败记录，可用 `--skip-native-codex` 仅跳过原生线程真实执行检查，不影响其他结果真实性。
- 界面验收 11/11 项通过，输出“Phase 24 界面验收：通过（11/11 项）”，更新 `dist/phase24/ui-acceptance.json` 与 4 张截图。
- 真实验收需要本机存在 Codex / Claude 本地会话数据及 `dist/phase20/phase20-events-all.db` 快照；验收使用受控 Git 验证仓库，不修改真实项目工作区。

### 5.2 桌面控制台手动验收

```powershell
python tools\desktop_app.py --runtime dist\phase24\manual-runtime --data-db dist\phase24\manual\manual.db --trae-db dist\phase24\trae-events-snapshot.db
```

或仅启动宿主：

```powershell
python tools\agenttransfer_host.py --port 18800 --no-browser --runtime dist\phase24\manual-runtime --data-db dist\phase24\manual\manual.db --trae-db dist\phase24\trae-events-snapshot.db
```

操作步骤：

1. 等待首页扫描完成，点击侧栏“任务迁移”。
2. 在“跨工具一键切换”选择项目、来源工具与目标 AI；选择一个或多个来源会话（默认勾选最近会话），选择上下文模式，可选填写 Token 上限。
3. 点击“预览迁移内容”，确认展示会话/消息数、开发记忆计数、Token 估算、目标仓库 Git 状态、主方案/降级方案与提示。
4. 点击“开始一键切换”：
   - 目标 Claude：在隔离 Git 工作树中查看 `AGENTTRANSFER_HANDOFF.md` 与 `CLAUDE.md`；
   - 目标 TRAE：查看隔离工作树 `AGENTTRANSFER_HANDOFF.md`、`.trae/rules/agenttransfer_handoff.md` 与 `.trae/mcp.json`；勾选预备 Hooks 时还会写入项目 `.trae/hooks.json` 并显示 armed；
   - 目标 Codex：默认尝试实验新线程；如不勾选“启用 Codex 实验性新线程”或实验能力失败，将展示降级原因与材料目录。
5. 在结果卡片核对：状态、自动化程度、是否降级及原因、Passport 校验、Token、TRAE Hooks 状态、迁移记录 ID、工作区/材料目录/交接文件路径与提示/边界说明。
6. 在“最近迁移”历史中确认出现“跨工具一键切换”记录。

## 6. 已知边界与如实说明

- 本阶段未升版、未改版本号、未构建安装包；当前代码版本保持 0.9.11。
- 真实数据六方向中的两个 Codex 目标方向采用显式“不启用实验新线程”的材料降级路径；Codex 原生新线程能力另以最小合成上下文真实建线程、注入并删除线程完成验证。不将真实会话内容注入本机 Codex 线程是出于最小暴露考虑，不是能力缺失。
- Codex 实验新线程不恢复原会话、不重放工具；`thread/inject_items` 注入历史在 `thread/items/list` 中回读为 `partial`，属于已知实验限制，结果与文档均如实披露。
- 真实环境未安装 Claude CLI，因此 Claude 工作区能够成功创建隔离工作树与交接入口，但 `.mcp.json` 的 Claude MCP 验证状态为 `mcp_unverified`；有 Claude CLI 时由既有 `attach_claude_workspace` 真实探测并配置。
- 真实 TRAE 工作区及 MCP 配置已验证；TRAE 一次性 Hooks 注入按官方文档协议实现，并通过本地真实 collector 子进程完成首次注入/二次不注入验证；未自动修改用户全局 TRAE Hook 配置，需用户在 TRAE 中信任工作区并启用项目 Hooks 后触发。
- 从统一数据库生成的 Passport 不包含工具调用轨迹、审批、系统提示词、模型身份与运行时依赖/进程/终端信息；这些缺失层在 Passport 与结果警告中明确列出，不伪装成完整恢复。
- 工作区目标基于目标仓库当前 HEAD 与捕获的当前代码现场快照创建隔离工作树；真实项目根目录在预览时检测到 47 项未提交变更并明确提示将进入快照。真实验收的工作树操作使用受控 Git 验证仓库，未改动真实项目工作区源码。
- `test_phase21_unified_data.py` 的旧 schema 版本硬编码断言差异为第二十三阶段升级 schema v2 的已知预期，本阶段未改动既有测试。
- 未使用真实模型或外部凭证；Chrome 界面验收使用本机 Chrome Headless 通过真实 HTTP 与页面交互。

## 7. 证据索引

- 真实后端验收：[phase24-verification.json](../dist/phase24/phase24-verification.json)
- 真实数据库副本：[agenttransfer-phase24.db](../dist/phase24/agenttransfer-phase24.db)
- 界面验收：[ui-acceptance.json](../dist/phase24/ui-acceptance.json)
- 界面截图目录：`dist/phase24/ui-check/screenshots/`
- 验收脚本：[test_phase24_switch.py](../tools/test_phase24_switch.py)、[phase24_verify.py](../tools/phase24_verify.py)、[phase24_ui_accept.py](../tools/phase24_ui_accept.py)
- 单元与回归日志：`dist/phase24/test-phase24.log`、`dist/phase24/regression-*.log`
