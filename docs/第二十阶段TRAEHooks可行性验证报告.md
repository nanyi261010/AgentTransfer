# 第二十阶段 TRAE Hooks 可行性验证报告

- 阶段：20
- 阶段状态：**验证通过**（真实 TRAE 会话 20 轮采集、界面逐条核对及 H05/H06/H09 附加观察均完成；未升版、未重新打包）
- 当前代码版本：0.9.11
- 阶段目标版本：V0.10.0-alpha（本阶段为可行性验证，暂未升版、未重新打包发布）
- 依据：[AgentTransfer-V1.0-Vibe-Coding开发书.md](AgentTransfer-V1.0-Vibe-Coding开发书.md) 第六章、第十三章第二十阶段、第十五章总控提示词

## 1. 本阶段目标

1. 在本机 TRAE 中国版实际版本上验证官方 Hooks 能否拿到：
   - `SessionStart`：`session_id`、`cwd`、`workspace_roots`、`source`
   - `UserPromptSubmit`：`prompt` 字段原文
   - `Stop`：`last_assistant_message` 字段原文
2. 实现独立 Hooks 采集器最小原型：不依赖 AgentTransfer 主程序运行，标准输入接收 JSON，落盘真实事件，异常不阻断 TRAE 对话。
3. 使用独立测试项目和测试会话验证，不覆盖已有全局 Hooks 配置。
4. 准备并验证中文、代码块、长消息、程序关闭后采集、用户中断与重新生成等测试步骤。
5. 输出真实采集验证记录、TRAE 版本及模式支持矩阵、完整性与缺失情况报告。

## 2. 实际完成内容

### 2.1 独立 Hooks 采集器原型

新增 `tools/trae_hooks.py`（仅标准库，无第三方依赖）：

- `collect --db <sqlite>`：从 stdin 读取一条 JSON 事件；提取 `hook_event_name`、`session_id`、`cwd`、`workspace_roots`；将完整原始 JSON 文本、SHA-256、字节数、接收时间写入 SQLite 表 `hook_events`。
- 采集器不向 stdout 输出任何内容，始终以退出码 `0` 返回；空输入、非 UTF-8、非法 JSON、非对象 JSON 只写入 `<db>.collector-errors.log`（不记录聊天正文），不会阻断 TRAE。
- 数据库忙时短暂重试（约 0.35 秒）；仍失败则写入 `<db>.pending/` 待补写队列，下一次采集成功时先补写队列再写入新事件。
- 支持并发写入：SQLite WAL 模式 + `BEGIN IMMEDIATE` + `busy_timeout`；测试中 8 个并发采集进程无事件丢失。
- 查询与导出：`summary`、`list`、`export` 子命令，供验证与交付报告使用。

### 2.2 项目级 Hooks 配置保护

新增于 `tools/trae_hooks.py` 的 `install` / `uninstall` 子命令（仅项目级）：

- 目标固定为 `<project>/.trae/hooks.json`，**不会写入** `%USERPROFILE%\.trae-cn\hooks.json`。
- 保留已有 Hooks 配置与未知顶层字段；原文件存在时先复制备份为 `hooks.json.bak-<时间戳>`，再临时文件 + `os.replace` 原子替换。
- 重复安装同一命令为幂等：第二次执行变更 `changed=false`，不产生新备份、不重复追加命令。
- 已有 `hooks.json` 无法解析或 `version` 不支持时停止写入并返回失败，不覆盖原文件。
- `uninstall` 只移除带 `--managed-by-agenttransfer` 标记的管理条目，保留其他 Hooks。

### 2.3 隔离实验场与验证脚本

新增 `tools/phase20_lab.py`：

- `setup`：在 `dist/phase20/lab/hook-lab-project` 创建独立测试项目、项目级 `.trae/hooks.json`、采集数据库 `<project>/.agenttransfer-hooks/events.db`、20 轮提示词文件 `20-round-prompts.md` / `.json`、`setup.json`；同时记录全局 `hooks.json` 前后是否存在及 SHA-256，要求保持不变。
- `verify`：按会话统计事件，逐条核对 20 条 `UserPromptSubmit.prompt` 是否与提示词原文完全一致，列出每条 `Stop.last_assistant_message` 的长度、SHA-256、预览、`stop_hook_active`、`loop_count`，校验 `content_sha256` 与必需字段，输出 `phase20-verification.json`。
- `verify` 在未获得用户界面逐条核对确认前，`ui_comparison` 固定为 `pending_user_review`，`phase20_pass_criteria_met` 固定为 `false`；只有显式传 `--ui-confirmed` 且 20 轮完整、完整性通过时才为 `true`。

### 2.4 提示词与附加测试步骤

`dist/phase20/lab/20-round-prompts.md` 提供 20 条顺序提示词，覆盖：

- 普通中文、中文标点
- 带 Python 代码块的提示词
- 多行文本、英文引号与反斜杠、JSON 字符串
- 表情符号、Markdown 列表
- 约 3000 字长用户输入（第 05 轮）
- 要求输出不少于 60 行 Python 代码的较长 AI 回复（第 15 轮）

为降低手动复制出错，实验项目内另生成 `rounds/01.txt` … `rounds/20.txt`，每个文件只保存对应提示词精确原文（无首尾多余字符）。

另附 H05 用户中途停止生成、H06 重新生成回复、H09 主程序关闭状态下的采集步骤说明。

## 3. 修改文件及原因

| 文件 | 变更 | 原因 |
| --- | --- | --- |
| `docs/AgentTransfer-V1.0-Vibe-Coding开发书.md` | 新增 | 保存本轮 V1.0 开发书基线 |
| `tools/trae_hooks.py` | 新增 | 第二十阶段独立 Hooks 采集器原型与项目级配置安装 |
| `tools/phase20_lab.py` | 新增 | 隔离实验场、20 轮提示词与采集验证脚本 |
| `tools/test_phase20_trae_hooks.py` | 新增 | 采集器、配置保护、PowerShell 命令接线、验证逻辑共 15 项测试 |
| `docs/第二十阶段TRAEHooks可行性验证报告.md` | 新增 | 本报告 |

未修改已有业务代码、原有测试、冻结测试或 `data/reservations.json`；未改 `APP_VERSION` / `PACKAGE_VERSION`，未构建 0.10.0-alpha 发布件。

## 4. 复用的已有模块

- 复用项目既有的 Python 标准库工具脚本风格与 `tools/test_*.py` 的 `unittest` 回归方式。
- 未复用 `passport.py` 的会话数据结构：本阶段只验证 TRAE Hooks 事件采集，不接入统一数据层与 UI（属于第二十一阶段）。

## 5. 数据结构变化

新增独立 SQLite 数据库文件（实验场路径 `dist/phase20/lab/hook-lab-project/.agenttransfer-hooks/events.db`），与现有 Agent Passport / host 数据库无耦合：

表 `hook_events`：

| 列 | 说明 |
| --- | --- |
| `id` | 自增序号 |
| `event_type` | 事件名：`SessionStart` / `UserPromptSubmit` / `Stop` 等 |
| `session_id` | 宿主提供的会话 ID |
| `cwd` | 事件中的工作目录 |
| `workspace_roots` | JSON 数组文本 |
| `payload_json` | 完整原始 JSON 文本 |
| `content_sha256` | `payload_json` UTF-8 字节的 SHA-256 |
| `payload_bytes` | `payload_json` 的 UTF-8 字节数 |
| `received_at` | 接收时间（带时区 ISO 8601） |
| `received_ts` | Unix 时间戳 |
| `source` | 固定 `trae_hook` |
| `schema_version` | 当前为 1 |

## 6. 本机环境与已完成验证

环境证据见 `dist/phase20/environment.json`：

| 项 | 值 |
| --- | --- |
| 操作系统 | Microsoft Windows 11 家庭版 中文版 |
| TRAE | `D:\ai\Trae CN\Trae CN.exe`，ProductVersion `3.4.38`，FileVersion `2.3.119685` |
| Python | 3.13.15 |
| 全局 Hooks 文件 | `C:\Users\<user>\.trae-cn\hooks.json` 实验前不存在 |

### 6.1 开发测试（合成载荷，不代表真实 TRAE 会话）

命令：`python tools\test_phase20_trae_hooks.py -v`

实际结果：`Ran 15 tests in 6.877s`，`OK`（完整日志见 `dist/phase20/test-phase20.log`）：

- 三类核心事件采集，中文、代码块、引号、换行、20000 字符以上回复原文完整保存；
- 非法 JSON / 空输入 / 非对象 JSON 均退出码 0、无 stdout、错误日志不含原始内容；
- 数据库被独占锁定时事件进入待补写队列，下一次采集自动补写且顺序与内容完整；
- 8 个并发采集进程无事件丢失、无待补写残留；
- 已有 Hooks 配置保留、备份、重复安装幂等、非法配置拒绝写入、卸载只删除管理条目、dry-run 不写文件；
- 在含中文、空格的项目路径下，通过 PowerShell 执行生成的 Hook 命令，stdin JSON 被正确采集（`test_05_powershell_hook_command_handles_quotes_chinese_space_paths`，退出码 0、stdout 为空、事件内容一致）；
- 验证脚本在合成 20 轮数据上能识别缺失轮次、篡改内容（SHA-256 不一致）和 Stop 不足；未用户确认时不能通过阶段验收。

### 6.2 实验场初始化

命令：`python tools\phase20_lab.py setup`

实际结果：

- 实验项目：`D:\Projects\AgentTransfer\dist\phase20\lab\hook-lab-project`
- Hooks 配置：`...\hook-lab-project\.trae\hooks.json`（含 `SessionStart` / `UserPromptSubmit` / `Stop` 三个事件，timeout=10s）
- 采集数据库：`...\hook-lab-project\.agenttransfer-hooks\events.db`（初始化时为空，尚无真实事件）
- 全局 `C:\Users\<user>\.trae-cn\hooks.json` 实验前后均不存在，未改动。

## 7. 真实 TRAE 会话验证记录

> 以下结果全部来自本机 TRAE CN 3.4.38 真实会话与官方项目级 Hooks，不是 6.1 的合成载荷测试。采集数据库：`dist\phase20\lab\hook-lab-project\.agenttransfer-hooks\events.db`；20 轮会话快照：`dist\phase20\session20-events.db`；含附加场景的全量快照：`dist\phase20\phase20-events-all.db`。

### 7.1 实际执行过程

1. 使用独立 TRAE 窗口打开实验项目目录 `D:\Projects\AgentTransfer\dist\phase20\lab\hook-lab-project`，在 `设置 > Hooks > 项目` 中启用项目 Hook。`.trae/hooks.json` 中 `SessionStart`、`UserPromptSubmit`、`Stop` 三个 Hook 均指向独立 Python 采集器，默认“沙箱运行”即可正常执行。
2. 最终有效会话 ID：`6b23c5fc56efc87ca04a8deb`。按 `rounds/01.txt`–`rounds/20.txt` 顺序发送 20 条提示词，一轮一条，等回复完成后发送下一条，期间不切换会话。
3. 20 轮完成后执行 `python tools\phase20_lab.py verify --db "dist\phase20\lab\hook-lab-project\.agenttransfer-hooks\events.db" --out "dist\phase20\phase20-verification.json"`；用户对照 TRAE 界面逐条确认 20 条 AI 回复与采集结果一致后，追加 `--ui-confirmed` 重新生成结果。最终 `prompts_matched=20`、`stop_count=20`、`integrity_ok=true`、`collection_complete=true`、`ui_comparison=confirmed_by_user`、`phase20_pass_criteria_met=true`。
4. 两次早期无效尝试已原样归档保留在 `dist/phase20/attempt1`、`attempt2`：尝试 1 跳过第 08 轮且第 10–20 轮未发送，仅匹配 7/20；尝试 2 误在旧会话继续发送且混入无关文本，无法按顺序构成 20 轮。最终只采用干净会话 `6b23c5fc...` 的 20 轮结果。
5. 附加场景 H05、H06 使用的新会话分别为 `6b23c8f956efc87ca04a8e96`、`6b23c93656efc87ca04a8ea6`。全量数据库含 3 个会话共 48 条事件，全部完整性校验通过；主验证通过 `--session 6b23c5fc56efc87ca04a8deb --ui-confirmed` 固定到 20 轮会话。

### 7.2 20 轮验证结果

| 检查项 | 预期 | 实际 | 结论 |
| --- | --- | --- | --- |
| SessionStart 收到且字段完整 | 1 条，含 `session_id`、`source=startup`、`cwd` | 1 条（id=1），`source=startup`，`session_id=6b23c5fc56efc87ca04a8deb`，`cwd`、`workspace_roots` 均为实验项目路径，另有 `agent_id=solo_agent`、`agent_type=solo_agent` | 通过 |
| UserPromptSubmit.prompt 与界面输入逐条一致 | 20/20 原文一致 | 20/20 条原文 SHA-256 匹配，无缺失、无重复 | 通过 |
| Stop.last_assistant_message 与界面回复逐条一致 | 20/20 原文一致 | 20/20 条回复原文与用户逐条核对一致（含第 15 轮 127 行代码块） | 通过 |
| 中文、标点、代码块、引号、反斜杠、表情符号 | 无乱码、无转义丢失 | 第 02/03/06/07/08/09/10 轮等特殊字符原文完整，无乱码、无转义丢失 | 通过 |
| 第 05 轮长用户输入 | 完整保存，无截断 | 3863 字符 / 8225 字节完整保存，SHA-256 匹配 | 通过 |
| 第 15 轮较长 AI 回复 | 完整保存或如实记录截断情况 | 3640 字符 / 3658 字节、127 行完整保存，SHA-256 校验通过，无截断 | 通过 |
| 主程序关闭时采集 | 不启动 AgentTransfer 桌面程序仍可采集 | 采集全程无 AgentTransfer 桌面进程，独立 Python 采集器由 TRAE 直接调用并写入 20 轮事件 | 通过 |
| 数据库完整性 | 全部事件 `content_sha256` 校验通过 | 最终全量 48 条事件全部校验通过，无待补写、无采集错误日志 | 通过 |
| 界面原文逐条核对 | 用户确认一致 | 用户已确认 20 条 AI 回复与界面原文一致，`ui_comparison=confirmed_by_user` | 通过 |

### 7.3 附加场景真实记录

| 编号 | 场景 | 预期观察 | 实际收到的事件 | 结论 |
| --- | --- | --- | --- | --- |
| H03 | 超长代码回复 | 第 15 轮 Stop 完整或记录截断 | 第 15 轮 `Stop`（id=31）完整捕获 127 行、3640 字符、3658 字节 Python 代码块，首尾代码块围栏完整，`text_content == last_assistant_message`，`stop_hook_active=false`、`loop_count=0` | 通过，无截断 |
| H05 | 用户中途停止生成 | 记录实际触发与缺失情况 | 会话 `6b23c8f9...` 收到 `SessionStart`（id=42，`source=startup`）与 `UserPromptSubmit`（id=43，提示词“请输出一段很长的 Python 代码，用于测试中途停止生成。”）；中途点击停止后**没有收到 `Stop` 事件**，也没有半截回复事件 | 已记录；中断轮无法靠 Stop 标记，只能依据“有提示无 Stop”推断为未完成/未知 |
| H06 | 重新生成回复 | 记录是否重复、缺失或顺序异常 | 会话 `6b23c936...` 依次收到：id=44 `SessionStart`、id=45 `UserPromptSubmit`、id=46 `Stop`（“重新生成测试第一版。”）、id=47 再次 `UserPromptSubmit`（同一提示词）、id=48 再次 `Stop`（同一回复）。无缺失或乱序，但产生一组重复的提示+回复事件；payload 无 message/turn/branch ID，无法区分“重新生成”与用户重复发送 | 已记录；重复事件需在后续数据层按分支策略处理，不能直接当作两条独立用户输入 |
| H09 | 主程序关闭 | 独立采集器仍能写入 | 采集全程本机无 AgentTransfer 桌面进程运行，所有事件均由 TRAE 直接调用独立 Python 采集脚本写入 SQLite | 通过 |

## 8. TRAE 版本及模式支持矩阵

| 宿主版本 | 平台 | 运行模式 | SessionStart | UserPromptSubmit.prompt | Stop.last_assistant_message | 证据 |
| --- | --- | --- | --- | --- | --- | --- |
| TRAE CN 3.4.38 | Windows 11 x64 | IDE 对话（项目级 Hooks，沙箱运行） | 支持，含 `session_id`、`source=startup`、`cwd`、`workspace_roots`、`agent_id`、`agent_type` | 支持，20/20 原文一致 | 支持，20/20 原文一致，长回复完整 | `dist/phase20/phase20-verification.json`、`dist/phase20/phase20-events-all.db` |
| TRAE CN 3.4.38 | Windows 11 x64 | SOLO / TraeWork | 未测试 | 未测试 | 未测试 | 无 |
| 其他版本 / macOS / Linux | — | — | 未测试 | 未测试 | 未测试 | 无 |

说明：官方文档（`https://docs.trae.cn/ide_automate-actions-with-hooks?lang=zh`、`https://docs.trae.cn/ide_hook-configuration-reference?lang=zh`）声明支持上述三个事件及字段；官方声明不能替代本机真实采集记录。

## 9. 完整性与缺失情况报告

### 9.1 原型已具备的完整性保障

- 每条事件保存完整原始 JSON 文本、UTF-8 字节数与 SHA-256，可用 `verify` 复核是否被篡改或损坏。
- 写入失败时落盘待补写文件，下一次成功采集自动按原接收时间补写。
- 错误日志只记录错误类型、长度、哈希，不记录聊天正文。

### 9.2 当前已知缺失与限制

- H05 实测：用户中途停止生成不会触发 `Stop`，采集器拿不到已生成的部分文本；只能结合“存在 `UserPromptSubmit` 但缺少 `Stop`”判断该轮未完成/状态未知，同一会话继续对话时需要辅助时间窗口区分。
- H06 实测：点击“重新生成”会再次触发一条相同的 `UserPromptSubmit` 和一条新的 `Stop`，payload 中没有 message/turn/branch ID，无法与用户重复发送同一提示区分；后续数据层必须设计分支/去重策略并保留原始事件。
- 早期实测中同一 `session_id` 在 TRAE 窗口恢复后出现过第二条 `SessionStart`（见归档 `attempt1/events.db`），说明该事件并非严格按 `session_id` 唯一，消费端需要容忍或按事件时间排序处理。
- 原型只配置并验证 `SessionStart`、`UserPromptSubmit`、`Stop` 三类事件；`PreToolUse`、`PostToolUse`、`Notification` 未接入（按开发书属于后续优先级）。
- Hooks 采集不到的内容：图片/附件原始文件本体、工具调用中间过程（除非进入 prompt 或最终回复文本）、用户本地未发送的草稿、模型名、运行模式、token 用量等。真实 payload 提供 `agent_id=solo_agent`、`agent_type=solo_agent`，但未提供模型名。
- 采集数据库当前为本地明文 SQLite，尚未接入统一数据库、设置界面、暂停/恢复、脱敏与删除功能（属于第二十一、二十三阶段）。
- 项目级 Hooks 需要用户在 TRAE 设置中信任目录并手动启用；全局 Hooks 管理、安装包稳定采集器路径、卸载解除连接尚未实现。
- 未修改版本号、未构建 V0.10.0-alpha 安装包或 exe；是否在阶段通过后升版与打包待用户决定。

## 10. 发现的问题

- 本机实际安装的 TRAE CN 版本为 3.4.38（ProductVersion），与早期文档记录的 3.4.28 不同；支持矩阵应按实际版本记录。
- 本机全局 `%USERPROFILE%\.trae-cn\hooks.json` 实验前不存在，实验使用的是独立项目级配置，未覆盖任何已有 Hooks；实验结束后仍不存在。
- 项目 Hook 的启用与目录信任依赖 TRAE 图形设置，无法由采集器自动完成；预设的 `.trae/hooks.json` 需在设置页启用项目 Hook 后才会执行（开启时不会覆盖已有配置）。
- 在 AgentTransfer 主窗口内通过项目切换打开实验项目时，TRAE `设置 > Hooks > 项目 > 创建` 仍会把 `.trae/hooks.json` 写到主窗口工作区根目录；实验项目必须用独立 TRAE 窗口打开后再启用，实验中误建到主仓库的空配置已清理。
- H05 中断生成不触发 `Stop`，H06 重新生成产生重复 `UserPromptSubmit`/`Stop` 对且无分支 ID，后续统一数据层需要专门处理（见 9.2）。

## 11. 未完成项

- [x] 真实 TRAE 会话 20 轮连续问答采集，并与界面原文逐条核对。
- [x] 真实样本中的中文、代码块、长消息结果记录。
- [x] H05 用户中途停止生成、H06 重新生成回复真实记录。
- [x] H09 主程序关闭状态下的真实验证记录（确认 AgentTransfer 未运行）。
- [x] 按真实结果补全第 7、8、9 节，并生成 `dist/phase20/phase20-verification.json`。
- [ ] 是否升级为 V0.10.0-alpha 并构建发布件（待用户决定；当前未改版本号、未打包）。

## 12. 下一阶段进入条件

1. 已完成：真实 TRAE 会话完成 20 轮连续问答采集，`phase20_lab.py verify` 显示 `prompts_match_all=true`、`stop_count=20`、`integrity_ok=true`。
2. 已完成：用户完成与 TRAE 界面原文的逐条核对，并以 `--ui-confirmed` 记录，`phase20_pass_criteria_met=true`。
3. 已完成：H05、H06、H09 均有真实观察记录，缺失与异常已按实测写明（见 7.3、9.2）。
4. 已完成：第 7、8、9 节按真实结果更新，全局 Hooks 配置保持未改动。

第二十阶段验证通过，可进入第二十一阶段（统一数据层与工具接入）；是否先升版或打包发布件由用户决定。
