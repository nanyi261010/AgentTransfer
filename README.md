# AgentTransfer

<p align="center">
  <strong>跨工具 / 跨设备 / 换人接力的 AI 编程项目安全交接舱</strong><br>
  在 <b>Claude Code ↔ Codex ↔ Cursor ↔ Antigravity ↔ TRAE</b> 五大 AI 编程工具之间迁移未提交代码现场、关键对话与规则约束——只读验包、8k 轻量上下文启动、<code>git worktree</code> 隔离恢复、MCP 按需回读历史。
</p>

<p align="center">
  <a href="./README_EN.md">English</a> ·
  <a href="./docs/HANDOFF_SPEC.md">Agent Passport 规范</a> ·
  <a href="./docs/PassportMCP使用说明.md">Passport MCP 桥</a> ·
  <a href="./LICENSE">MIT License</a>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.10%2B%20(Zero%20Third--Party%20Deps)-3776AB?logo=python&logoColor=white" alt="Python 3.10+">
  <img src="https://img.shields.io/badge/Platform-Windows%2010%2F11%20%7C%20Source%20Cross--Platform-0078D6" alt="Platform">
  <img src="https://img.shields.io/badge/Adapters-Claude%20Code%20%7C%20Codex%20%7C%20Cursor%20%7C%20Antigravity%20%7C%20TRAE-7C3AED" alt="Adapters">
  <img src="https://img.shields.io/badge/Protocol-Agent%20Passport%20v0%20%2B%20MCP-10B981" alt="Agent Passport + MCP">
  <img src="https://img.shields.io/badge/License-MIT-F59E0B" alt="MIT License">
</p>

---

## 为什么做 AgentTransfer？

当你在某一个 AI 编程工具里把功能写到一半，遇到 **额度耗尽、切换模型宿主（Claude Code ↔ Codex ↔ Cursor ↔ Antigravity ↔ TRAE）、从实验室台式机切回笔记本、或把半成品交给队友接着做** 时，通常会卡在两难里：

- **复制粘贴 50 页聊天记录**：混杂大量废话与工具日志，直接塞爆新会话上下文，甚至不小心把 `.env` 密钥粘出去；
- **只推一个 `git diff` 或让 AI 写份 `handoff.md`**：未提交的暂存/未跟踪文件容易漏，黑盒摘要常把“哪些文件冻结不能改、哪个方案已经踩坑放弃”丢掉，接手者还得重头追问背景。

**AgentTransfer** 的做法是：**默认全本地处理、零上传**，从本机各工具会话库中按项目提取记录并过滤后台子代理噪音，连同当前未提交代码现场与提取出的规则/决策打成可校验的 **Agent Passport** 交接包；接手端先做**只读完整性与缺失项核验**，在 **8,000 tokens 预算**内生成轻量启动入口，在**隔离的 `git worktree`** 中恢复现场，并把全量历史挂到 `history/` 与 **MCP Server** 供新 Agent 按需检索。

> **工程诚实原则**：AgentTransfer 追求的是**“可核验的最大保真 + 显式缺失清单”**，不承诺物理上不成立的“原聊天窗口无损克隆”（`full_agent_transfer` 始终为 `false`）。所有未采集或不可迁移项（如模型内部状态、环境变量具体值、宿主系统提示词）都会在接手第一屏如实列出。

---

## 界面与真实交接闭环

### 1. 只读验包与上下文预算压缩
导入交接包后不执行包内任何命令、不改原项目文件，直接展示上下文压缩比、已提取的规则与决策、脱敏统计与恢复策略：

![只读检查摘要与 8k 上下文预算](docs/assets/showcase-02-inspect-budget.jpg)

### 2. 六类接手目标与隔离恢复配置
关联本机真实源码目录（Git 仓库优先创建独立 `git worktree`，无 Git 源码目录支持完整快照隔离复制），一键生成五大 AI 编程工具原生入口或纯交接材料目录：

![选择接手工具与隔离工作区](docs/assets/showcase-03-targets-worktree.png)

### 3. 新工具首轮即接续开发
在隔离 `worktree` 中打开 TRAE 后，新 Agent 读取受预算约束的 `AGENTTRANSFER_HANDOFF.md`（并可通过 MCP 按需检索 `history/` 分段原文），首轮即可对齐既有约束、提交基线与待办任务：

![TRAE 在隔离 worktree 中接续开发](docs/assets/showcase-04-trae-resume.png)

---

## 与传统交接方式的对比

| 维度 | 复制粘贴聊天记录 | 让大模型总结 `handoff.md` | **AgentTransfer** |
| --- | --- | --- | --- |
| **未提交代码现场** | 需手工整理，极易漏掉未跟踪文件 | 不处理工作树状态 | **一键打包暂存 / 未暂存 / 未跟踪改动，并在隔离 `worktree` 还原** |
| **历史噪音与上下文** | 全量灌入，极易超限或稀释注意力 | 黑盒摘要，常丢掉边界约束与被否决方案 | **自动隐藏后台子代理会话 + 默认 8k tokens 启动计划 + `history/` 与 MCP 按需回读** |
| **密钥与隐私边界** | 极易误粘 Token / `.env` / 绝对路径 | 依赖模型自觉，无硬性保证 | **确定性底线：环境变量只记名不记值；凭证/Token 规则脱敏；可选外发前显式授权披露** |
| **原项目目录安全** | 手工打补丁易覆盖本地未提交进度 | 易直接污染当前分支 | **原仓库零写入、不 `reset`；隔离 `git worktree` + 重复接手归属核验** |
| **可审计与可复现** | 停留在一次性聊天窗口 | 无哈希与证据坐标 | **SHA-256 逐文件校验 + 分层保真度声明 + 显式缺失清单 + `receive-report.json`** |

---

## 系统架构

```mermaid
flowchart LR
  subgraph Sources["本机来源适配器（100% 只读探测）"]
    S1["Codex<br/>state_5.sqlite + .jsonl/.zst"]
    S2["Claude Code / Desktop<br/>JSONL + local_*.json 真实路径解析"]
    S4["Cursor<br/>cursorDiskKV 主键范围查询 + workspaceStorage"]
    S5["Antigravity（反重力）<br/>conversation_summaries.db + transcript_full 回填"]
    S3["TRAE<br/>Hooks 采集 / 仅项目现场 / 粘贴"]
  end

  subgraph Engine["AgentTransfer 核心引擎（纯本地 Python 标准库）"]
    F1["子代理去噪 & 同项目多会话合并"]
    F2["确定性密钥脱敏 & 规则/决策草稿提取"]
    P["Agent Passport 交接包<br/>manifest + turns.jsonl + Git 快照"]
    CP["统一上下文计划 context-plan.v1<br/>默认 8k tokens 预算 + history/ 分段归档"]
  end

  subgraph Targets["隔离恢复与宿主接入"]
    WT["独立 Git Worktree / 源码快照<br/>（绝不污染原工作目录）"]
    T1["TRAE 工作区<br/>HANDOFF.md + .trae/rules + SessionStart Hook"]
    T2["Claude Code 工作区<br/>受管 CLAUDE.md + spaces.json 项目登记"]
    T4["Cursor 工作区<br/>.cursor/rules/*.mdc + .cursor/mcp.json"]
    T5["Antigravity 工作区<br/>.agents/rules + 受管 GEMINI.md + MCP"]
    T3["Codex 新线程（实验）<br/>app-server 注入筛选后可见对话"]
    MCP["Passport MCP Server<br/>passport_get_context 按需翻阅历史"]
  end

  S1 & S2 & S4 & S5 & S3 --> F1 --> F2 --> P --> CP --> WT
  WT --> T1 & T2 & T4 & T5 & T3
  P -.stdio JSON-RPC.-> MCP
  MCP -.按需回读未加载历史.-> T1 & T2 & T4 & T5 & T3
```

---

## 核心特性

- **五端真实存储适配与子代理去噪**
  - **Codex**：只读解析 `~/.codex/state_5.sqlite` 与 rollout 记录（Windows 随包内置 `zstd.exe` 开箱解压 `.zst`），按项目根路径最长前缀分组，**自动隐藏 `exec` / `cli` / `subagent` 与已归档后台线程**。
  - **Claude Code / Desktop**：同时扫描 `~/.claude/projects` 与桌面端 `local-agent-mode-sessions` 嵌套沙箱，从 `local_*.json` 与环境元数据还原真实宿主机项目目录（告别 `host-cwd` 乱码分组），支持同一项目多会话按时间合并交接。
  - **Cursor**：只读 URI + `PRAGMA query_only=ON` 打开 `globalStorage/state.vscdb`，严格使用 `cursorDiskKV` 主键范围查询（`composerData:*` 与 `bubbleId:<id>:*`，绝不拷贝数十 GB 大库或扫描 `checkpointId` 快照），结合 `workspaceStorage/*/workspace.json` 映射真实项目目录，还原 `fullConversationHeadersOnly` 顺序与 `toolFormerData` 工具审批，并提供 `agent-transcripts/*.jsonl` 回退支持。
  - **Antigravity（Google 反重力）**：只读解析 `~/.gemini/antigravity/conversation_summaries.db` 与 `brain/<id>/.system_generated/logs/transcript.jsonl`（自动按 `step_index` 从 `transcript_full.jsonl` 回填截断字段），精准识别并隐藏 `nesting_depth > 0`、`parent_conversation_id` 及 `agent_name`（如 `research` 工作流子代理）噪音会话。
  - **TRAE**：支持 **Hooks 自动采集会话**（`SessionStart` / `UserPromptSubmit` / `Stop` 原文与 SHA-256 证据引用，绝不编造未采集的工具调用）、**仅项目现场（`disk_only`）** 与 **手动粘贴（显式标记 `unverified`）** 三种透明模式，拒绝静默降级。
- **统一上下文预算计划（`agenttransfer.context-plan.v1`）**
  - 默认 **8,000 tokens** 启动预算（含 25% 安全余量计量），优先保留任务目标、硬约束、关键决策与近期上下文；未加载的全量对话自动切分为 `history/index.json` + 相对路径分段文件。
  - 支持可选 **BYOK AI 辅助筛选**：外发前强制展示接收方、候选数与脱敏范围（剔除密钥、工具日志与本机绝对路径），模型仅允许返回严格白名单候选编号与评分，校验失败自动回退本地确定性筛选。
- **零污染 `git worktree` 恢复与五端宿主集成**
  - **TRAE 工作区**：写出单一正文 `AGENTTRANSFER_HANDOFF.md`、`.trae/rules/agenttransfer_handoff.md` 与 `.trae/mcp.json`，可选武装一次性 `SessionStart` Hook 并自动唤起 TRAE 打开新工作区。
  - **Claude Code 工作区**：写入幂等受管短入口 `CLAUDE.md`（`@AGENTTRANSFER_HANDOFF.md`），并原子备份、签名登记至 Claude 桌面端 `spaces.json` 项目列表。
  - **Cursor 工作区**：写入标准 MDC 规则 `.cursor/rules/agenttransfer-handoff.mdc`（`alwaysApply: true` 短引导）并安全备份合并项目级 `.cursor/mcp.json`。
  - **Antigravity 工作区**：写入 `.agents/rules/agenttransfer_handoff.md` 与 `GEMINI.md` 受管 `@[AGENTTRANSFER_HANDOFF.md]` 引用（严守 24KB 单规则上限），支持安全备份合并全局 `~/.gemini/config/mcp_config.json`。
  - **Codex 新线程（实验性）**：通过本机 Codex `app-server` 创建新线程并分批注入筛选后的可见对话（不再全量灌入 `turns.jsonl`），失败自动保存进度或降级为通用交接材料。
- **内置 Passport MCP Server（带路径移动自愈）**
  - `python tools/passport_mcp.py`（或 `AgentTransfer.exe --mcp`）通过标准 `stdio` JSON-RPC 2.0 暴露只读检索工具（含 `passport_get_context` 分页/角色/前后文检索）与显式自述采集工具 `agenttransfer_capture`。
  - 支持 `--passport-id` 本机索引自愈：交接包目录移动后，只需在桌面端重新打开一次，既有 `.trae/mcp.json` 无需手改即可自动定位新路径。

---

## 快速开始

### 方式 A：从源码直接运行（零第三方依赖，推荐开发者）

**环境要求**：Python **3.10+**、Git **2.x**（无需 `pip install` 任何第三方包，开箱即跑）。

```bash
git clone https://github.com/nanyi261010/AgentTransfer.git
cd AgentTransfer

# 启动本地桌面控制台（绑定 127.0.0.1 随机会话 Token，自动打开工作台）
python tools/agenttransfer_host.py
```

首次体验可直接点击「接手项目」右下角的 **「载入示例交接包」**：程序会在临时运行目录自动准备示例 Git 仓库与标准 `Agent Passport`，让你在不触碰任何个人项目的前提下走完 **只读检查 → 上下文预算预览 → 隔离 `worktree` 恢复** 全流程。

### 方式 B：Windows 便携版（免装 Python）

从 [GitHub Releases](../../releases) 下载最新的 `AgentTransfer-x.y.z-portable.zip`（或安装包），校验 `SHA256SUMS.txt` 后解压双击 `AgentTransfer.exe` 即可运行。

### 方式 C：命令行与 MCP Server 模式

```powershell
# 1. 作为 MCP Server 启动（供 TRAE / Claude Code / Codex 按需检索未加载历史）
python tools\passport_mcp.py --passport "D:/path/to/your-passport"

# 2. 使用便携版 exe 启动 MCP 并执行配置自检
AgentTransfer.exe --mcp --passport "D:/path/to/your-passport" --passport-id "ap-xxxx" --check
```

更多 MCP 宿主配置（`.trae/mcp.json`、Claude `.mcp.json`、Cursor `.cursor/mcp.json`、Antigravity `mcp_config.json`、`~/.codex/config.toml`）详见 **[Passport MCP 桥使用说明](docs/PassportMCP使用说明.md)**。

---

## 支持矩阵与能力边界

图例：**支持** = 已打通并有回归测试覆盖；**实验** = 依赖宿主外部接口或登录态，失败可自动降级；**有限** = 仅代码与材料层，不含会话原文。

| 来源 \ 接手目标 | TRAE 隔离工作区 | Claude Code 工作区 | Cursor 工作区 | Antigravity 工作区 | Codex 新线程 | 仅导出交接材料 |
| --- | --- | --- | --- | --- | --- | --- |
| **Codex**（SQLite + `.jsonl`/`.zst`） | 支持 | 支持 | 支持 | 支持 | 实验（新建线程注入筛选上下文） | 支持 |
| **Claude Code / Desktop**（JSONL） | 支持 | 支持（自动登记 Projects） | 支持 | 支持 | 实验 | 支持 |
| **Cursor**（`cursorDiskKV` / JSONL） | 支持 | 支持 | 支持 | 支持 | 实验 | 支持 |
| **Antigravity**（SQLite + `transcript`） | 支持 | 支持 | 支持 | 支持 | 实验 | 支持 |
| **TRAE（Hooks 已采集会话）** | 支持 | 支持 | 支持 | 支持 | 实验 | 支持 |
| **TRAE（显式仅项目现场 `disk_only`）** | 有限（Git + 规则） | 有限 | 有限 | 有限 | 有限 | 支持 |

### 显式缺失清单（接手首屏同步披露）

以下内容**不会**被迁移，也绝不会伪造：
1. **原宿主原生聊天窗口状态**（各宿主无公开会话水合接口，`full_agent_transfer = false`）；
2. **模型内部隐式状态**（KV Cache、未写进对话的隐式推理）；
3. **环境变量具体值与密钥**（仅记录变量名，敏感凭证一律脱敏阻断）；
4. **运行中进程、端口与终端会话**（仅做静态环境清单与只读依赖核查）；
5. **未开启 TRAE Hooks 之前的历史旧对话，以及 TRAE 内部未公开的工具调用明细**。

---

## 仓库目录结构

```text
AgentTransfer/
├── app/
│   ├── host/                  # 统一桌面控制台前端（工作台 / 交出 / 接手 / 会话中心 / 开发记忆）
│   ├── desktop/               # 桌面单页视图模板与样式
│   └── assets/                # 静态演示资源
├── schema/
│   ├── agentpassport.v0.schema.json   # Agent Passport v0 核心契约（manifest / agent / turn）
│   ├── handoff.v0.schema.json         # 项目级交接与证据契约
│   ├── bundle.v0.schema.json          # 归档包结构 Schema
│   └── guard.v0.schema.json           # 隔离 worktree 提交守卫 Schema
├── tools/
│   ├── agenttransfer_host.py  # 本地安全 HTTP 宿主（127.0.0.1 + 单次运行 Token + 原生文件对话框）
│   ├── unified_console.py     # 统一控制台路由与五端编排接口
│   ├── passport.py            # Agent Passport 剥离（detach）、只读验包（inspect）与挂载核心
│   ├── context_filter.py      # context-plan.v1 预算筛选、8k 计量与 history/ 分段输出
│   ├── attach_dispatch.py     # TRAE / Claude Code / Codex / 通用目录恢复分发器
│   ├── codex_native.py        # Codex SQLite + .zst rollout 解析与 app-server 线程注入
│   ├── claude_native.py       # Claude Code / Desktop 会话解析与真实项目路径还原
│   ├── cursor_native.py       # Cursor cursorDiskKV 主键范围查询与 workspaceStorage 映射
│   ├── antigravity_native.py  # Antigravity 会话索引过滤与 transcript_full 截断回填
│   ├── trae_hooks.py          # TRAE Hooks 事件采集器与策略门控
│   ├── passport_mcp.py        # 标准 stdio JSON-RPC 2.0 MCP Server
│   ├── reliability.py         # 凭证/路径确定性脱敏、配置与 SQLite 自动备份恢复
│   ├── guard.py & review_gate.py # 冻结测试保护、范围守卫与首提干净副本验收门
│   ├── zstd/                  # Windows x64 内置官方 zstd 解压后端（BSD-3-Clause）
│   └── test_*.py              # 标准库 unittest 全量回归测试套件
└── docs/
    ├── HANDOFF_SPEC.md        # Agent Passport 与 Context Plan 开放格式规范
    ├── PassportMCP使用说明.md # MCP Server 工具契约与五端配置指南
    └── ...                    # 架构演进、来源能力探测与阶段验证报告
```

---

## 运行测试

本项目测试全部基于 Python 标准库 `unittest` 编写，无需联网或额外依赖（共 640+ 项单元与阶段回归用例）：

```powershell
$env:PYTHONUTF8 = "1"

# 运行当前 v1.1.0 核心契约回归套件（五端会话适配、8k 上下文预算、脱敏可靠性、隔离恢复与可用性）
python -m unittest `
  tools/test_phase31_antigravity.py `
  tools/test_phase31_cursor.py `
  tools/test_zstd_backend.py `
  tools/test_s7_4_claude_agent_sessions.py `
  tools/test_phase20_trae_hooks.py `
  tools/test_phase26_reliability.py `
  tools/test_phase29_context_budget.py `
  tools/test_phase29_targets.py `
  tools/test_phase30_usability.py -v
```

---

## 路线图（Roadmap）

- [x] Claude Code / Codex / Cursor / Antigravity / TRAE（Hooks）五端会话读取、项目归组与子代理去噪
- [x] `agentpassport.v0` 标准交接包、`context-plan.v1` 8k 上下文预算与 `history/` 分段归档
- [x] 隔离 `git worktree` 恢复、六类接手目标与 Passport MCP Server 自愈桥
- [ ] 独立跨平台 CLI（`agenttransfer pack` / `inspect` / `restore`）一键全局安装（`pipx` / `uv tool`）
- [ ] 提取「踩坑黑名单（已否决方案 Do NOT Retry）」与一键复制剪贴板轻量交接卡
- [ ] 新增更多 AI Coding 宿主适配器（Cline、Gemini CLI、Windsurf）
- [ ] macOS / Linux 原生桌面打包与系统路径探测完整实测
- [ ] 补充跨设备、跨账号、多开发者的公开基准对照实验数据集

欢迎提交 Issue、PR 或为新的 AI 编程工具编写 Source Adapter！

---

## 许可证

本项目基于 **[MIT License](./LICENSE)** 开源。  
仓库内 `tools/zstd/` 随附的官方 Zstandard 二进制遵循其原有的 **BSD-3-Clause** 许可证（详见 `tools/zstd/LICENSE` 与 `tools/zstd/SOURCE.json`）。
