# 第十三阶段：Codex 原生线程水合验收开发书

- 状态：待确认；先验收，再决定是否继续扩展
- 前置：[第十二阶段原生会话水合可行性探测报告](第十二阶段原生会话水合可行性探测报告.md)、`tools/codex_native.py`、`tools/passport.py`
- 一句话：**用真实 Codex app-server 验证 `thread/start` + `thread/inject_items` 是否接受 Passport 历史，尤其是历史工具调用/结果；根据结果决定原型保留、降级还是撤回。**

---

## 0. 为什么下一步是验收，而不是继续加功能

阶段 12 已把 `codex_thread` 原型写出来，但只在 fake transport 上跑过，真实 app-server 只做了 `initialize` 握手。当前最大的未证明假设只有一个：

> `thread/inject_items` 是否接受我们映射的 `function_call` / `function_call_output`，以及注入历史是否会触发工具重放。

这个假设不验证，继续做 TRAE、审批、运行时或 UI 都会建立在不稳定的地基上。因此本阶段只做一件事：**真实验收 + 根据证据收口**。

---

## 1. 阶段 12 已证实 / 未证实

### 已证实

- Codex CLI `0.155.0` 默认 app-server schema 含 `thread/start`、`thread/inject_items`、`thread/read`、`thread/items/list`、`thread/delete`。
- `thread/start` 支持 `cwd`、`baseInstructions`、`developerInstructions`、`model`、`ephemeral`。
- `thread/inject_items` 入参为 `threadId` + `items`，`items` 在 schema 中不约束元素结构。
- `thread/resume.history` / `thread/resume.path` 只在 `--experimental` schema 中出现，且标注 `[UNSTABLE]` / 云端专用。
- 本机 48 条 Codex thread 中，只有 5 条记录指向的 rollout 实际存在；43 条已被压缩为 `.jsonl.zst`。
- TRAE CLI 只有 `chat` 新建，没有 `resume` / `inject`；TRAE 会话库 `database.db` 非标准 SQLite，不能离线读取。

### 未证实

- `thread/inject_items` 是否接受 `function_call` / `function_call_output`。
- 是否接受 Passport 的工具名：`commandExecution`、`mcpToolCall`、`fileChange`。
- 注入历史是否会触发工具重放。
- `message` 的 `input_text` / `output_text` 是否被 app-server 接受。
- 大批量 item、超长结果、重复 `call_id` 的真实行为。
- `thread/items/list` 是否能稳定回读注入项并核对数量。

---

## 2. 范围

### 本阶段做

1. **S1 验收环境**：定义 disposable 环境、清理规则、脱敏规则、canary 规则。
2. **S2 分层注入验收**：按“空线程 → 消息 → 单工具调用 → 真实 Passport”逐层验证。
3. **S3 失败与限额验收**：重复 `call_id`、缺失结果、超大结果、超大 instructions、app-server 错误。
4. **S4 回读与清理**：`thread/items/list` 核对数量；`thread/delete` 清理验收线程。
5. **S5 证据收口**：写阶段 13 验收报告，明确通过/失败/不可用。
6. **S6 回归**：阶段 12 新测试、阶段 11、阶段 9、阶段 8 guard 继续通过。

### 本阶段不做

- 不恢复原 Codex session，不调用 `thread/resume`、`codex resume/fork/queue`。
- 不自动调用 `turn/start`；需要模型续跑时，只在人工确认后单独执行。
- 不做 TRAE 原生会话水合；阶段 12 已确认没有可见入口。
- 不做 Claude Code、审批记录导入、进程/打开文件/终端恢复。
- 不把 `full_agent_transfer` 改成 `true`。
- 不跑 A11、最终 `verify.py`，不发布。
- 不改冻结测试、`data/reservations.json`、旧 handoff schema。

---

## 3. 验收环境与安全边界

### 3.1 首选：独立测试机 / 独立 Codex 账号

- 独立机器或独立 Windows 用户。
- 独立 Codex 登录，避免验收线程污染主账号历史。
- 独立临时仓库，仓库内只放最小 fixture 文件。
- 验收结束后用 `thread/delete` 删除本次创建的线程；删除失败则记录 thread id，不重试破坏性操作。

### 3.2 只能用主账号时

必须同时满足：

- 用户明确同意创建并删除一个真实 Codex 线程。
- 线程名使用固定前缀，例如 `agenttransfer-acceptance-<run_id>`，便于识别。
- 不注入真实密钥、token、用户隐私消息；使用合成 Passport。
- 不使用 `turn/start` 自动续跑；如需模型回忆测试，必须单独人工确认。
- 验收报告只写 thread id、计数、错误码，不写消息正文。

### 3.3 `CODEX_HOME` 与登录

- 优先使用独立 `CODEX_HOME`，但独立目录默认没有登录凭证。
- **不要复制 `auth.json` 到临时目录**作为默认做法；这会把凭证扩散到临时路径。
- 如果独立 `CODEX_HOME` 无法登录，记录 `auth_unavailable`，改用独立测试机/账号；不得把“未登录”写成通过。
- 如果用户明确同意在主 `CODEX_HOME` 验收，报告必须写明 `codex_home=user_default`。

### 3.4 工具重放 canary

在 synthetic Passport 中放一个无副作用 canary 工具调用：

```text
function_call name=commandExecution
arguments={"command":"cmd /c echo agenttransfer-canary > canary.txt"}
```

注入后检查：

- `canary.txt` 不存在 → 未发生工具重放。
- `canary.txt` 存在 → 立即判定失败，停止后续验收，保留文件作为证据。

不使用删除文件、网络请求、安装依赖等有副作用的 canary。

---

## 4. 验收矩阵

| 编号 | 场景 | 输入 | 通过标准 | 失败记录 |
| --- | --- | --- | --- | --- |
| T0 | 离线回归 | fake transport | 阶段 12 的 8 项测试通过 | 直接阻塞 |
| T1 | initialize + thread/start | 空历史、最小 cwd | 返回 thread id；无 JSON-RPC error | `thread_start_failed` |
| T2 | 仅消息 | 1 条 user + 1 条 assistant | `inject_items` 返回 `{}`；`items/list` 计数 ≥ 2 | `message_items_rejected` |
| T3 | 单工具调用 + 结果 | `commandExecution` + `function_call_output` | 注入成功；canary 不存在 | `tool_items_rejected` / `tool_replayed` |
| T4 | 真实 Passport 小样本 | 复制真实 Passport 并裁剪为前 20 个 turn（不改原 Passport） | 注入成功；计数与 report 一致 | `real_passport_rejected` |
| T5 | 重复 `call_id` | 两个相同 call_id | 第二个被跳过并计数；不伪造配对 | `duplicate_handling_wrong` |
| T6 | 缺失结果 | function_call 无 output | 只注入 function_call；计数 `tool_output_result_missing` | `missing_output_fabricated` |
| T7 | 超大结果 | result_ref > 512 KB | 跳过 output；保留 function_call；不截断正文 | `large_output_truncated` |
| T8 | 回读 | `thread/items/list` | 返回的注入 item 数不少于 `injected`；多出的系统 item 记录差值，不判失败 | `items_list_unavailable` 记 partial |
| T9 | 清理 | `thread/delete` | 新线程删除成功；或明确记录删除失败 | `cleanup_failed` |
| T10 | 人工续跑（可选） | `turn/start` + 只读、不批准工具 | 模型能引用 canary/call 结果；未执行工具 | `turn_start_not_approved` |

T10 不是默认步骤。只有用户明确同意消耗模型额度、并接受模型可能尝试调用工具时才执行。

---

## 5. 实现任务

### S1：新增验收测试（gated，不影响日常测试）

新增 `tools/test_phase13_codex_native_acceptance.py`：

- 默认 `@unittest.skipUnless(os.environ.get("AGENTTRANSFER_CODEX_ACCEPTANCE") == "1", ...)`。
- 只有显式设置环境变量才启动真实 app-server。
- 复用 `tools/codex_native.py` 的 `build_plan` / `CodexAppServerClient`，不复制协议实现。
- T1 直接调用 `CodexAppServerClient.request("thread/start", ...)`，不经过 `build_plan`（`build_plan` 会拒绝空历史）；T2 起才用 `build_plan`。
- 合成 Passport 放在临时目录；临时仓库只放 fixture。
- 每个测试结束时：
  - 尝试 `thread/delete` 清理本次 thread；
  - 记录 `thread_id`、`injected`、`items_list_count`、`canary_exists`；
  - 不输出消息正文。
- 测试顺序：T1 → T2 → T3 → T4；T5–T8 可独立。
- 如果 T1 失败，后续测试 `skip`，报告 `blocked_by_thread_start`。

建议环境变量：

```powershell
$env:AGENTTRANSFER_CODEX_ACCEPTANCE = "1"
$env:AGENTTRANSFER_CODEX_BIN = "C:\...\codex.exe"
$env:AGENTTRANSFER_CODEX_HOME = "C:\...\codex-acceptance-home"  # 可选
python -m unittest tools.test_phase13_codex_native_acceptance -v
```

### S2：验收回读

在验收测试中新增只读核对：

1. `thread/items/list`（具体分页参数按 schema 读取，不猜）。
2. 统计返回 item 数量；注入项数量应不少于 `injection.injected`。多出的系统 item 记录差值，不直接判失败。
3. 如果分页未取完，记录 `items_list_truncated`，不把“未取完”写成“数量不一致”。
4. 不打印 item 正文；只记录类型计数和总数。

如果 `thread/items/list` 不可用或返回结构不符合预期，记录 `items_list_unavailable`，T8 记 `partial`，不得写成 pass。

### S3：根据结果决定映射策略

#### 情况 A：`function_call` / `function_call_output` 被接受

- 保留当前映射。
- 在报告中写 `tool_items=accepted`。
- 仍保留 `full_agent_transfer=false`，因为审批、运行时、原 session 仍未恢复。
- 可在后续阶段考虑 `turn/start` 续跑，但不在本阶段自动做。

#### 情况 B：工具 item 被拒绝，但错误明确指向 item 类型

按顺序尝试，且每次只改一个变量：

1. 记录完整错误码/消息（脱敏）。
2. 检查 schema 中是否存在更贴近 Codex 原生历史的 `custom_tool_call` / `custom_tool_call_output`；只有 schema 支持且能保持 `call_id` 时才试验。
3. 如果仍拒绝，降级为 **messages-only**：
   - 只注入 `message`；
   - `tool_items_omitted` 计数；
   - 报告 `session_injection=new_thread_messages_only`；
   - 明确写“会话拓扑未注入”，不得声称无损。

#### 情况 C：工具 item 被接受但 canary 文件出现

- 立即停止。
- 报告 `tool_replayed=true`。
- 不删除 canary 文件，保留作为证据。
- 结论：当前 `inject_items` 路径不安全，撤回 `codex_thread` 的真实运行入口，只保留 dry-run / fake transport。

#### 情况 D：`thread/inject_items` 超时或 5xx

- 不自动重试；记录 thread id 与已确认注入批次。
- 如果 thread 已创建，报告 `partial_new_thread_items`。
- 需要重跑时使用新的 run id，不复用旧线程。

### S4：报告与 CLI 收口

根据验收结果，只做必要修改：

- `attach_codex_thread` 报告增加：
  - `injection.tool_items`：`accepted` / `rejected` / `messages_only` / `unverified`。
  - `injection.readback`：`verified` / `partial` / `unavailable`，只含计数。
  - `injection.canary`：`not_replayed` / `replayed` / `not_run`。
- 文本渲染增加上述三项，不输出正文。
- 如果 T3 失败，`codex_thread` 的帮助文本明确写“仅消息模式”，或暂时禁用真实运行，保留 `--dry-run`。

不做：

- 不为了让验收通过而修改 schema 或伪造 item。
- 不把 `commandExecution` 改名成 Codex 内置工具来“碰运气”；改名会制造错误的工具语义。
- 不把失败重试包装成成功。

### S5：文档与回归

- 新增 `docs/第十三阶段Codex原生线程水合验收报告.md`，记录：
  - Codex 版本、平台、`codex_home` 类型（独立/主账号）。
  - 每个 T 编号的 pass/fail/blocked/partial。
  - 失败错误码与脱敏消息。
  - thread id、注入计数、回读计数、canary 结果。
  - 最终决定：保留 / 降级 / 撤回。
- 更新阶段 12 报告中的“未验证”项，指向阶段 13 结果。
- 回归：
  - 阶段 13 gated 测试（仅验收环境运行）；
  - 阶段 12 8 项；
  - 阶段 11 24 项；
  - 阶段 9 全量 159 项；
  - 阶段 8 guard 21 项。
- 不跑最终 `verify.py`，不发布，不写 A11。

---

## 6. 完成定义（DoD）

1. T1–T9 在真实 Codex app-server 上执行，并留下机器可读的验收记录。
2. 每个检查项明确标 `pass` / `fail` / `blocked` / `partial`，不允许用“应该可以”代替。
3. 如果工具 item 被接受：
   - 报告写 `tool_items=accepted`；
   - canary 必须为 `not_replayed`；
   - `full_agent_transfer` 仍为 `false`。
4. 如果工具 item 被拒绝：
   - 报告写 `tool_items=rejected` 或 `messages_only`；
   - 明确写“会话拓扑未完整注入”；
   - 不发布、不宣称原生水合成功。
5. 如果 canary 被重放：
   - 停止真实运行入口；
   - 报告写 `tool_replayed=true`；
   - 保留证据，不自动清理。
6. 所有新增测试默认 skip；不设置验收环境变量时，日常测试不创建任何真实线程。
7. 冻结文件未改动；A11 未执行；`full_agent_transfer=false`。

---

## 7. 风险与开放问题

### 风险

- `thread/inject_items` 可能只接受当前线程产生的新 item，不接受历史 item；如果是这样，Codex 侧原生水合不可用。
- 历史 `commandExecution` / `mcpToolCall` / `fileChange` 可能被 app-server 拒绝，或要求特定 `namespace`。
- 注入历史可能让模型“以为”工具执行过，从而在后续 turn 中错误引用；这属于语义风险，不是重放风险，报告需标明。
- `thread/items/list` 可能不返回完整历史，导致回读只能记 partial。
- 主账号验收会留下线程；清理失败会污染用户历史。

### 需要用户确认

1. 是否有独立测试机 / 独立 Codex 账号？没有的话，本阶段只能做到 T0 + dry-run，不能写真实通过。
2. 是否允许在主账号创建一个带固定前缀的真实线程，并在验收后删除？
3. 是否允许执行一次人工确认的 `turn/start` 回忆测试（会消耗模型额度，可能尝试工具调用）？
4. 如果 T3 失败，是否接受降级为 messages-only，还是暂停 `codex_thread` 真实入口？

---

## 8. 文件变更清单（预计）

| 文件 | 变更 |
| --- | --- |
| `tools/test_phase13_codex_native_acceptance.py` | 新增，gated 真实验收测试 |
| `tools/codex_native.py` | 仅在验收结果要求时修改：回读、canary、tool item 状态 |
| `tools/passport.py` | 仅在验收结果要求时修改：报告字段、文本渲染、真实入口开关 |
| `docs/第十三阶段Codex原生线程水合验收报告.md` | 新增，记录 pass/fail/blocked/partial |
| `docs/第十二阶段原生会话水合可行性探测报告.md` | 更新“未验证”项，指向阶段 13 |

不修改：

- `tests/test_booking_limits.py`
- `tests/test_booking_conflict.py`
- `data/reservations.json`
- `schema/agentpassport.v0.schema.json`
- 旧 handoff schema

---

## 9. 一句话收口

**先用真实 app-server 证明 `thread/inject_items` 接受历史工具项且不重放；证明不了就降级为 messages-only，证明会重放就撤回真实入口。任何结果都不把 `full_agent_transfer` 改成 true。**
