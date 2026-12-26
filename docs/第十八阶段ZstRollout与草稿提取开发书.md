# 第十八阶段 Zst Rollout 与任务/决策草稿提取开发书（第三步）

- 阶段：18 / 四步计划中的第三步
- 状态：开发书，未开工
- 目标：读取 Codex `.jsonl.zst` rollout，补回源内 system prompt / 工具结果，并从会话中自动提取任务与决策草稿
- 依赖：第十七阶段的迁出锁、状态机、桌面剥离入口
- 本步不做：自动改写 Passport 的 `memory/task.json`、自动“定稿”决策、Claude 原生会话水合、A11、最终 `verify.py`、发布

## 1. 目标

解决当前最大的数据缺口：

```text
Codex 会话
  ├─ SQLite item        → 已有 turns
  └─ .jsonl.zst rollout → 目前完全不读
        ├─ system prompt / developer instructions
        ├─ function_call_output / custom_tool_call_output
        └─ 用户任务与决策线索
```

第三步要做的是一条离线、可复核的链路：

```text
.zst 探针 → 解压 → 复用现有 rollout 解析 → 补指令/工具结果
                              └→ 规则提取任务/决策草稿（带坐标、带置信度）
```

草稿是“候选”，不是事实。任何草稿都不能静默写进 canonical `memory/task.json` 或 `memory/decisions.json`。

## 2. 当前事实与阻断项

### 2.1 已在开发机确认

| 项 | 结果 |
| --- | --- |
| Python | 3.13.15 |
| `compression.zstd`（3.14 标准库） | 不可用 |
| PATH 中的 `zstd` | 未找到 |
| `zstandard` Python 模块 | 开发机已安装，但项目未声明、exe 未打包 |
| Codex CLI | 0.155.0，存在 `debug`、`migrate-rollouts` 等命令 |
| 现有解析 | `load_codex_rollout` 遇到 `.zst` 直接返回 `compressed_rollout_unavailable` |

### 2.2 阻断决策：zstd 后端

项目硬约束是“不引入第三方依赖”。因此必须先决定用哪条解压路径，未决定前不得进入 S1。

| 方案 | 行为 | 优点 | 代价 | 结论 |
| --- | --- | --- | --- | --- |
| A 外部 `zstd` | 用户安装/指定 `zstd.exe`，应用校验后调用 | 不引入 Python 依赖；自包含性最好 | 用户需安装；没有时功能不可用 | **已选定** |
| B 打包 `zstandard` | 将模块打进 exe / 源码包 | 开箱即用 | 明确违反“无第三方依赖”；需批准、许可证审查、打包与漏洞维护 | 未选 |
| C 复用 Codex CLI | 通过 `codex debug` / `migrate-rollouts` 导出 | 不新增解压器 | 调试接口不稳定；可能写库；不保证输出完整记录 | 未选，仅保留探针 |
| D 不实现 | 保持 `compressed_rollout_unavailable` | 完全合规 | `.zst` 会话继续缺指令/工具结果 | 未选 |

用户已确认选择 **方案 A：外部 zstd**。S0 需要拿到一个可执行、可校验版本的 `zstd` 路径；当前开发机 PATH 和常见安装目录均未发现 `zstd`，在拿到真实二进制前，S0 的真实解压证据无法完成。

S0 必须产出 `zstd_backend` 决策并留证据。无论选 A 还是 B，后续代码只依赖统一接口，不把分支散落到解析器里。

约束：

- 未获批准前，生产代码不得 `import zstandard`。
- 外部二进制必须校验版本、固定参数、无 shell、带超时和输出上限。
- 没有可用后端时返回 `zstd_backend_unavailable`，不得静默跳过、不得把半截内容当完整。

### 2.3 `.zst` 是否权威

Codex 0.155.0 提供 `migrate-rollouts`，说明 `.zst` 可能是旧版/待迁移数据。S0 必须确认：

- 选中线程的权威数据是 SQLite 还是 rollout。
- rollout 的最后记录时间是否落后于 SQLite。
- rollout 是否包含压缩/截断迹象。
- 若 rollout 不是权威来源，只补它确实包含的内容，报告写 `rollout_not_authoritative` 和差异，不宣称“完整恢复”。

## 3. S0：只读探针

### 3.1 输入

```text
passport.py probe-zstd
  [--zstd <path>]
  [--sample <rollout.jsonl.zst>]
  [--json]

passport.py probe-rollout
  --session <id>
  [--codex-home <dir>]
  [--json]
```

### 3.2 必须回答

| 编号 | 问题 | 通过标准 | 未通过 |
| --- | --- | --- | --- |
| Z1 | 哪个解压后端可用 | 至少一个后端能解出已知样本 | `zstd_backend_unavailable` |
| Z2 | 后端版本与路径 | 记录 path、version、调用参数 | 不调用 |
| Z3 | 样本完整性 | 解压后 JSONL 逐行解析成功率 100% | `rollout_corrupt` |
| Z4 | 压缩/解压哈希 | 两者都记录，可复跑 | 不生成草稿 |
| Z5 | 多帧/大文件 | 记录帧数、大小、耗时；限流生效 | 拒绝该文件 |
| Z6 | 与 SQLite 的关系 | 判断是否权威、是否落后 | 标 `rollout_not_authoritative` |
| Z7 | 实际收益 | system prompt / tool output 是否真的补回 | 如实写无收益 |

### 3.3 输出

```text
dist/phase18/zstd-probe.json
{
  "schema_version": "agentpassport.zstd_probe.v0",
  "python": "3.13.15",
  "backend": {"kind": "external|stdlib|module|none", "path": "...", "version": "..."},
  "sample": {"path": "...", "compressed_sha256": "...", "decompressed_sha256": "...", "records": 0, "invalid_lines": 0},
  "limits": {"max_compressed_bytes": 0, "max_decompressed_bytes": 0, "timeout_seconds": 0},
  "decision": {"approved_by_user": true, "option": "A"},
  "limitations": []
}
```

S0 不写 Passport、不写 Codex 数据、不改 SQLite；只读源文件并记录哈希。

## 4. 解压与 rollout 读取

### 4.1 模块

新增 `tools/zstd_backend.py`：

```text
detect_backend(explicit_path=None) -> Backend
Backend.available -> bool
Backend.kind -> "stdlib|external|module|none"
Backend.decompress_to_bytes(path, max_bytes, timeout) -> bytes
```

优先级：

1. `compression.zstd`（若运行时支持）。
2. 显式配置的外部 `zstd`（参数/环境变量/界面选择）。
3. `none`。

`zstandard` 模块只有在方案 B 获批准后才加入后端，且必须在 `zstd-probe.json` 和构建清单里可见。

### 4.2 读取规则

- 先验 zstd 魔数 `28 B5 2F FD`；不是则 `unsupported_rollout_format`。
- 源文件先复制到临时目录，计算压缩哈希；解压后计算解压哈希；源文件只读。
- 解压结果按行解析；记录物理行号（1-based）到 `line_numbers`，与 `records` 对齐。
- 空行跳过；无效 JSON 行计数，保留行号，不伪造记录。
- 默认上限：压缩 256 MiB、解压 512 MiB、2,000,000 行、120 秒；超限 `rollout_too_large` / `rollout_timeout`。
- 截断/损坏：`rollout_corrupt`，带已完成字节数；不得把部分结果标成完整。
- 解压后的正文不写入 Passport；只写由它派生的 turns、指令、结果和草稿。

### 4.3 接入 `load_codex_rollout`

改 `passport.load_codex_rollout`：

- `.jsonl.zst` 不再直接拒绝，改为调用后端。
- 返回增加：
  - `compressed: true/false`
  - `compressed_sha256`
  - `decompressed_sha256`
  - `line_numbers`
  - `zstd_backend`
- 现有 `sha256` 保持“解析所用 JSONL 的哈希”语义，避免破坏旧报告；新增字段说明压缩文件哈希。
- `source` 增加 `rollout_jsonl_zst`。
- 后端不可用：仍返回 `unavailable`，原因 `zstd_backend_unavailable`，行为与现在等价。

`probe_codex_rollout` 增加后端、压缩哈希、行数、权威性字段；不输出正文。

### 4.4 对现有保真度的真实影响

解压成功后，现有 `merge_rollout_tool_outputs` 和 `write_rollout_instructions` 可直接复用：

- `system_prompt`：只有 rollout 内确实存在 base instruction 才从 missing 变 full；否则继续 missing。
- `tool_results`：配对成功才提升；未配对结果仍进 orphan/limitations。
- `conversation`：不因解压自动变 full；仍按消息映射率计算。
- `memory/policy`：不因解压自动变 full；草稿不等于规则。
- `full_agent_transfer`：预计仍为 false，除非所有层真的齐全。

报告必须写“哪些层从什么变成什么”，不能只写“已补全”。

## 5. 任务/决策草稿提取

### 5.1 原则

- 纯规则、离线、确定性；不调用模型。
- 只输出候选，不覆盖 canonical memory。
- 每条草稿必须有至少一条可复核证据；没有证据就不输出。
- 不把“助手说要做”当成“已经做”；不把“没有反对”当成“已决定”。
- 宁可少提，不可编造。

### 5.2 输入

- 解压后的 rollout records + 行号。
- 现有 turns（用于定位消息和工具调用）。
- session_meta / turn_context（只取已确认字段）。

### 5.3 草稿类型

| 类型 | 来源 | 提取规则 | 默认置信度 |
| --- | --- | --- | --- |
| `current` | 最后一条用户请求 | 取最后一条非空用户消息；若之后有明确改口，取改口 | medium |
| `completed` | 明确的 `task_complete` 事件；或用户确认完成 | 只认源内显式完成信号 | high/medium |
| `next` | 最后一条助手计划/总结中的列表项 | 只取显式列表；不把普通叙述拆成待办 | low |
| `decision` | 用户明确选择/批准；助手明确陈述决定及理由 | 需要“决定/采用/改为/不要/必须/同意/可以”等显式标记 | medium |
| `decision` | 仅有方案对比、没有选择 | 标记 `proposed`，不是 `decided` | low |

明确禁止：

- 从工具调用成功推断“任务完成”。
- 从助手建议推断“用户同意”。
- 从文件存在推断“已交付”。
- 用摘要代替原话。

### 5.4 输出结构

`session/extraction/drafts.json`：

```json
{
  "schema_version": "agentpassport.extraction_drafts.v0",
  "generated_at": "...",
  "rules_version": "draft-rules.v1",
  "source": {
    "kind": "codex",
    "session_id": "...",
    "rollout_path": "...",
    "compressed_sha256": "...",
    "decompressed_sha256": "...",
    "backend": "external|stdlib|module",
    "authoritative": true
  },
  "tasks": [
    {
      "draft_id": "task-001",
      "kind": "current|completed|next",
      "text": "...",
      "confidence": "high|medium|low",
      "status": "draft",
      "evidence": [
        {
          "line": 12,
          "record_ordinal": 10,
          "record_type": "<S0 确认的记录类型>",
          "payload_type": "<S0 确认的 payload 类型>",
          "quote": "最多 240 字符",
          "call_id": null
        }
      ]
    }
  ],
  "decisions": [
    {
      "draft_id": "dec-001",
      "text": "...",
      "rationale": "...",
      "status": "proposed|decided|superseded|unresolved",
      "confidence": "high|medium|low",
      "evidence": [
        {
          "line": 34,
          "record_ordinal": 31,
          "record_type": "<S0 确认的记录类型>",
          "payload_type": "<S0 确认的 payload 类型>",
          "quote": "最多 240 字符",
          "call_id": null
        }
      ]
    }
  ],
  "limitations": []
}
```

同时生成：

- `session/extraction/drafts.md`：人类可读，带行号与原文引用。
- `session/extraction/extraction-report.json`：规则版本、计数、跳过原因、backend、哈希。

### 5.5 去重、上限与置信度

- 空白归一化后按文本哈希去重。
- 任务最多 20 条，决策最多 20 条；超出按“最后出现优先”截断，并写 limitation。
- `high` 只用于源内显式完成/决定信号；`medium` 用于明确用户请求/改口；`low` 用于助手计划或方案对比。
- 每条 evidence 的 quote 必须能在对应行找到；找不到则该条草稿不输出，并计 `evidence_mismatch`。

### 5.6 与 Passport 的关系

- 新 detach 且开启提取：drafts 写在 Passport 的 `session/extraction/` 下，纳入 checksums；canonical `memory/task.json`、`memory/decisions.json` 不改，保真度不因此提升。
- 对已发布的旧 Passport 补提取：只写 sidecar 目录 `<passport>.extraction/`，绝不改 Passport 本体和 checksums。
- 本步不实现“一键把草稿写入 handoff”。原因是 handoff 需要 `allowed_paths`、`verification.commands`、`rules` 等无法从草稿安全推断的字段；自动补齐等于编造。
- 桌面只展示草稿、置信度、证据坐标，并提供“导出选中草稿”；导出物不是合法 handoff，界面必须标明。

## 6. 状态机与桌面接入

### 6.1 状态机

- 解压属于 detach 的 `parsing` 子阶段，不新增顶层状态，避免改坏第十七阶段状态机。
- 进度事件增加 `extracting`（信息事件），仍落在 `parsing` 状态内。
- 解压失败：detach 整体 `failed`，错误码 `zstd_backend_unavailable` / `rollout_corrupt` / `rollout_too_large`。
- 草稿提取失败：不阻断 detach；Passport 正常 `published`，报告加 `draft_extraction_failed`，不生成 drafts。
- 锁仍是第十七阶段的迁出锁，按来源会话加锁；不新增第二把锁。

### 6.2 后端接口

`passport/detach-env` 增加：

```json
{
  "zstd": {
    "available": true,
    "backend": "external",
    "version": "...",
    "path": "..."
  }
}
```

`passport/detach-start` 增加：

```json
{"extract_drafts": true, "zstd_path": "..."}
```

`passport/detach-state` 的 steps 中出现 `extracting` 事件时，界面展示“正在提取任务/决策草稿”。

### 6.3 界面

在第十七阶段的剥离卡片中增加：

- zstd 后端状态：可用/不可用/路径/版本。
- “读取 .zst 并提取任务/决策草稿”复选框。
  - 无后端时禁用，并显示“需要安装 zstd 或批准打包解压模块”。
- 成功后新增“草稿”区域：
  - 任务草稿：当前/已完成/下一步，置信度徽标。
  - 决策草稿：提议/已决定/已废弃。
  - 每条可展开证据：行号、记录类型、原文引用。
  - “导出选中草稿”按钮。
- 文案必须写：
  - “草稿是候选，不会自动写入任务/决策。”
  - “没有证据或置信度低的条目请人工核对。”
  - “解压只读，不改源 rollout。”

## 7. CLI

```text
# 探针
passport.py probe-zstd [--zstd <path>] [--sample <file>]

# 带 .zst 读取与草稿提取的 detach
passport.py detach --source codex --session <id> \
  [--codex-home <dir>] [--zstd <path>] [--extract-drafts] \
  --out <dir>

# 对已有 Passport 从源 rollout 补提取
passport.py extract-drafts --passport <dir> \
  [--rollout <file>] [--zstd <path>] \
  --out <sidecar-dir>

# 独立探针
passport.py probe-rollout --session <id> [--codex-home <dir>]
```

错误码：

| 错误码 | 含义 |
| --- | --- |
| `zstd_backend_unavailable` | 没有可用解压后端 |
| `rollout_corrupt` | 解压失败/截断/非法行超限 |
| `rollout_too_large` | 超过压缩/解压/行数上限 |
| `rollout_timeout` | 解压超时 |
| `rollout_not_authoritative` | rollout 落后于 SQLite，只补已有内容 |
| `draft_extraction_failed` | 草稿提取失败，但 Passport 已发布 |
| `evidence_mismatch` | 草稿引用无法在源行复核 |

## 8. 代码改动清单

| 文件 | 改动 |
| --- | --- |
| `tools/zstd_backend.py` | 新增：后端探测、外部二进制校验、解压、上限/超时 |
| `tools/draft_extract.py` | 新增：任务/决策规则、证据绑定、去重、置信度、drafts 输出 |
| `tools/passport.py` | `load_codex_rollout` 支持 `.zst`；`probe_codex_rollout` 增字段；`detach_codex` 接 `--extract-drafts`；新增 `extract-drafts`、`probe-zstd`、`probe-rollout` |
| `tools/agenttransfer_host.py` | detach-env 返回 zstd 状态；detach-start 接 `extract_drafts`/`zstd_path`；结果带 drafts 摘要 |
| `app/host/index.html` / `host.js` | zstd 状态、提取复选框、草稿列表/证据/导出 |
| `tools/test_zstd_backend.py` | 后端探测、外部调用、超时、超限、损坏 |
| `tools/test_draft_extract.py` | 任务/决策规则、证据、去重、置信度、空结果 |
| `tools/test_phase18_zst_rollout.py` | `.zst` detach、system prompt/tool 结果补齐、sidecar、UI 静态 |
| `tools/build_phase8_package.py` / `build_desktop_exe.py` | 仅方案 B 时打包 `zstandard`；版本 0.9.0 |
| `docs/ZstRollout与草稿提取使用说明.md` | 后端安装/选择、命令、错误码、草稿核对 |
| `docs/第十八阶段ZstRollout与草稿提取报告.md` | 验收后生成 |

方案 A 不新增 Python 依赖；方案 B 必须先改依赖约束和打包清单，不能在代码里偷偷 import。

## 9. 测试矩阵

| 编号 | 场景 | 断言 |
| --- | --- | --- |
| Z1 | 无后端 | `zstd_backend_unavailable`；无 Passport、无 drafts |
| Z2 | 外部 zstd 正常 | 哈希、记录数、行号与样本一致 |
| Z3 | 外部 zstd 超时 | 进程被杀，`rollout_timeout`，无部分发布 |
| Z4 | 解压超限 | `rollout_too_large`，临时文件清理 |
| Z5 | 损坏/截断 | `rollout_corrupt`，不把半截当完整 |
| Z6 | 多帧 zstd | 完整解出，行号连续 |
| Z7 | 非 zstd 文件 | `unsupported_rollout_format` |
| R1 | `.zst` 含 session_meta 指令 | system_prompt 从 missing 变 full，引用可核对 |
| R2 | `.zst` 含 function_call_output | 工具结果配对成功；未配对仍计 orphan |
| R3 | rollout 落后 SQLite | 标 `rollout_not_authoritative`，不宣称完整 |
| D1 | 最后用户请求 | current 草稿，medium，证据行正确 |
| D2 | 用户明确改口 | 取改口，旧请求标 superseded 或低置信 |
| D3 | 助手计划列表 | next 草稿，low；不把叙述拆条 |
| D4 | 明确决定 + 理由 | decision 草稿，medium/high，quote 可复核 |
| D5 | 仅方案对比 | `proposed`，不是 `decided` |
| D6 | 无证据候选 | 不输出，计 `evidence_mismatch` |
| D7 | 去重/上限 | 不重复，超限有 limitation |
| P1 | 旧 Passport 补提取 | 只写 sidecar，Passport checksums 不变 |
| U1 | 无后端界面 | 复选框禁用，文案给出解决方式 |
| U2 | 草稿展示 | 置信度、行号、quote 可见；可导出 |
| U3 | 不自动写 memory | `memory/task.json`、`memory/decisions.json` 不变 |

回归：phase 16 的 30 项、phase 17 的 21 项、phase 9 s7/s13、guard 21 项必须保持通过。

## 10. 验收步骤

1. 运行 `probe-zstd`，确认后端选择与证据；没有后端时明确失败。
2. 选一个真实 `.jsonl.zst` Codex 会话，运行 `probe-rollout`，核对压缩/解压哈希与记录数。
3. 运行带 `--extract-drafts` 的 detach：
   - 源 rollout 哈希前后一致。
   - system prompt/工具结果确有补回时，报告写出具体层变化；没有则如实写无收益。
   - `session/extraction/drafts.json` 每条都有行号与 quote。
4. 逐条抽查草稿：行号能在解压内容中定位，quote 原文一致；无证据条目不存在。
5. 确认 `memory/task.json`、`memory/decisions.json` 未被草稿改写，`full_agent_transfer` 没有被抬高。
6. 在桌面版勾选“读取 .zst 并提取草稿”，看到草稿与证据；点击导出，得到选中条目。
7. 对一个旧 Passport 运行 `extract-drafts`，确认只生成 sidecar，原 Passport 哈希不变。
8. 无后端、损坏文件、超时三种情况分别验证错误码，均无半成品。

## 11. 风险与回退

| 风险 | 处理 |
| --- | --- |
| 无 zstd 后端 | 阻断，不实现；或按批准方案 A/B 解决 |
| 外部二进制被替换/恶意 | 用户显式选择路径；校验版本；固定参数；无 shell；超时 |
| 解压炸弹 | 压缩/解压/行数/时间四重上限 |
| rollout 非权威 | 与 SQLite 对比后标注，只补已有内容 |
| 规则误提取 | 只出草稿、低置信、必须带证据、不写 canonical |
| 语言差异导致规则失效 | 规则版本化；宁可少提；测试覆盖中英文样本 |
| 草稿含敏感内容 | quote 限长；报告不打印正文；Passport 本机保存 |
| 方案 B 违反依赖约束 | 未经批准不得实施；打包清单必须显式 |
| 旧 Passport 被改坏 | 只写 sidecar；不碰原 checksums |

## 12. 本步完成定义

1. zstd 后端已选定并有真实解压证据；无后端时 fail-closed。
2. `.zst` rollout 能复用现有解析，system prompt / 工具结果按实际内容补回，不夸大。
3. 任务/决策草稿带证据坐标、置信度、规则版本；无证据不输出。
4. 草稿不自动写 canonical memory；旧 Passport 补提取只写 sidecar。
5. 桌面能显示后端状态、提取开关、草稿与证据，并导出选中项。
6. 回归测试通过；未运行 A11、未运行最终 `verify.py`、未发布。
