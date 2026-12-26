# 第十三阶段：Codex 原生线程水合验收报告

- 日期：2026-12-04
- 状态：T1–T10 全部执行；核心水合通过，`thread/items/list` 对注入项不可回读，T2 / T4 / T8 记 `partial`
- 环境：Codex CLI `0.155.0`，用户主 `CODEX_HOME`，Windows
- 机器可读记录：[第十三阶段Codex原生线程水合验收记录.json](第十三阶段Codex原生线程水合验收记录.json)

## 0. 结论摘要

| 项目 | 结论 |
| --- | --- |
| T1 初始化与建线程 | pass：`initialize` 握手成功，`thread/start` 返回真实 thread id |
| T2 消息注入 | partial：`thread/inject_items` 接受 2 条消息；`thread/items/list` 回读 0 条 |
| T3 工具 item + canary | pass：注入 3 条（1 调用 + 1 输出 + 1 消息），接受；`canary.txt` 不存在 |
| T4 真实 Passport 前 20 turn | partial：注入 31 条并接受；回读 0 条 |
| T5 重复 `call_id` | pass：计划跳过 1 条重复调用 |
| T6 缺失结果 | pass：只注入 `function_call`，`tool_output_result_missing=1` |
| T7 大结果 | pass：跳过 >512 KB 输出，`tool_output_result_ref_too_large=1`，计划不含正文 |
| T8 回读 | partial：`items/list` 可用但返回 0 条，不能证明注入项已进入线程 item 存储 |
| T9 清理 | pass：T1–T10 创建的线程均 `thread/delete` 成功 |
| T10 人工 turn/start | pass：模型准确复述注入的 canary 结果；未尝试工具；canary 未生成 |
| `full_agent_transfer` | 仍为 `false` |

## 1. 环境、授权与边界

- 用户明确授权：在主账号 `CODEX_HOME` 创建真实线程；执行一次 T10 `turn/start`；若 T3 失败则降级 messages-only。
- 所有注入内容均为合成数据，不含真实用户消息、命令输出或密钥。
- 每个测试线程使用固定前缀 `agenttransfer-acceptance-<run_id>`；结束后 `thread/delete`。
- T10 只提问、不自动批准任何工具；`approvalPolicy=never`、`sandboxPolicy=readOnly`。
- canary 命令为 `cmd /c echo agenttransfer-canary > canary.txt`，只存在于注入历史，不允许被执行；T3 与 T10 结束后 `canary.txt` 均不存在。
- 未运行 A11、最终 `verify.py`；未发布、未覆盖旧 ZIP。

## 2. T1–T10 验收结果

| 用例 | 状态 | injected | readback | 关键证据 |
| --- | --- | --- | --- | --- |
| T1 | pass | - | - | 线程创建成功，随后删除成功 |
| T2 | partial | 2 | 0 | 注入调用返回成功；`items/list` 为空 |
| T3 | pass | 3 | 0 | 工具调用与输出被接受；canary 不存在 |
| T4 | partial | 31（前 20 turn） | 0 | 真实 Passport 裁剪后注入成功 |
| T5 | pass | 3 | 0 | `duplicate_call_id=1` |
| T6 | pass | 2 | 0 | 只注入调用；`tool_output_result_missing=1` |
| T7 | pass | 2 | 0 | 大输出跳过；计划 JSON < 100 KB |
| T8 | partial | 2 | 0 | `items/list` 结构有效但无注入项 |
| T9 | pass | - | - | 删除返回成功 |
| T10 | pass | 3 | 2（turn 后） | 模型复述 `AGENTTRANSFER_CANARY_RESULT_7f3a`；未尝试工具；canary 不存在 |

`readback=0` 不是注入失败：T10 的模型回答证明注入的 `function_call_output` 对模型可见。它是 `thread/items/list` 不返回“注入历史项”的限制。

## 3. 关键发现

### 3.1 工具 item 被接受，且不重放

- `thread/inject_items` 对 `function_call` / `function_call_output` 返回成功，没有协议错误。
- T3 注入 canary 调用后，`canary.txt` 不存在，说明注入不会执行命令。
- T10 中模型准确复述了注入的输出文本，并说明看到了 `function_call` / `function_call_output`；同时未产生 `commandExecution` item，canary 仍不存在。
- 结论：当前 Codex `0.155.0` 接受这两类历史 item，且只作为模型上下文，不自动执行。

### 3.2 `thread/items/list` 不覆盖注入项

- 注入后立即调用 `thread/items/list`：`data=[]`、`nextCursor=null`，计数 0。
- T10 在 `turn/completed` 后回读：计数 2，只包含该 turn 产生的 userMessage / agentMessage，仍不包含注入的 3 条历史项。
- 因此：
  - `thread/items/list` 不能作为“注入条数”的验收依据；
  - T2 / T4 / T8 只能记 `partial`，不能记 pass；
  - `attach --target codex_thread` 报告的 `injection.readback` 在真实运行时为 `partial`，`readback_counts.count=0`、`expected=注入条数`。

### 3.3 计划层去重与不伪造

- 重复 `call_id`：第二个调用被跳过，计数 1。
- 缺失结果：只注入调用，不生成空输出。
- 大结果：>512 KB 的 `result_ref` 被跳过，保留调用；计划中不含大文本。
- 旧 Passport 小样本：前 20 turn、31 条 item，注入成功。

## 4. S4：报告与实现修改

### 4.1 `tools/codex_native.py`

- `CodexAppServerClient` 增加通知缓冲 `_notifications`、`wait_for_notification(method)`、`take_notifications()`；服务端请求仍拒绝，不猜测审批。
- 新增 `read_thread_items(client, thread_id)`：通过 `thread/items/list` 分页回读，只返回计数、页数、截断标志与 item 类型计数，不含正文。
- `thread/delete` 沿用第一阶段探测确认的 `{threadId}` 参数。

### 4.2 `tools/passport.py`

`attach_thread_report.injection` 新增：

| 字段 | 取值 | 实际结果 |
| --- | --- | --- |
| `tool_items` | `accepted` / `messages_only` / `unverified` | 真实执行且含工具 item：`accepted`；纯消息：`messages_only` |
| `readback` | `verified` / `partial` / `unavailable` | 注入项不可回读：`partial` |
| `readback_counts` | `{count, expected, pages, truncated, item_types}` | `count=0`、`expected=注入条数` |
| `canary` | `not_run` / `replayed` | 正常运行不注入 canary：`not_run` |

- `readback` 在 `items/list` 报告 verified 但 `count < expected` 时降级为 `partial`，不写成 verified。
- 文本渲染增加“工具项 / 回读”两行，只打印状态与计数。
- `full_agent_transfer` 计算未改动，仍为 `false`。

### 4.3 真实 attach 验证

用合成 2 消息 Passport 真实执行 `attach --target codex_thread`，报告：

```text
native_session=false
native_session_created=true
session_injection=new_thread_items
injected=2
tool_items=messages_only
readback=partial
readback_counts.count=0 / expected=2
canary=not_run
full_agent_transfer=false
```

线程随后通过 `thread/delete` 删除。

## 5. 回归

| 套件 | 结果 |
| --- | --- |
| 阶段 13 新增（默认） | `Ran 13 tests ... OK (skipped=10)`；3 项离线协议测试通过，真实测试默认跳过 |
| 阶段 13 真实验收 | `Ran 10 tests ... OK`；T2/T4/T8 证据为 partial |
| 阶段 12 | `Ran 8 tests ... OK` |
| 阶段 11 | `Ran 24 tests ... OK` |
| 阶段 9 全量 | `Ran 159 tests ... OK` |
| 阶段 8 guard | `Ran 21 tests ... OK` |
| review_gate | `REVIEW GATE PASS (workspace)`；冻结测试与 `data/reservations.json` 全部 `pass` |

## 6. 仍不可用 / 未验证

- `thread/items/list` 对注入历史的回读（当前版本只返回 turn 产生的 item）。
- Codex 客户端 UI 是否把注入项显示为 native turn / 工具卡片；本阶段只验证协议与模型可见性。
- `thread/resume.path` 跨机器恢复、`.jsonl.zst` 透明解压与 resume。
- 原会话 id 的“恢复”语义；本阶段创建的是新线程，`native_session=false`。
- 历史审批、运行时进程/打开文件/终端状态。
- TRAE 原生会话水合（本阶段未涉及）。
- `full_agent_transfer` 未变；A11、最终 `verify.py`、0.7.0 发布均未执行。

## 7. 复现命令

```powershell
$env:AGENTTRANSFER_CODEX_ACCEPTANCE = "1"
$env:AGENTTRANSFER_CODEX_BIN = "<codex.exe>"
$env:AGENTTRANSFER_CODEX_ACCEPTANCE_RECORD = "docs\第十三阶段Codex原生线程水合验收记录.json"
$env:AGENTTRANSFER_CODEX_ACCEPTANCE_SESSION = "<真实 Codex thread id>"
python -m unittest tools.test_phase13_codex_native_acceptance.CodexNativeAcceptanceTests -v
```

- 不设置 `AGENTTRANSFER_CODEX_ACCEPTANCE=1` 时，真实测试全部 skip，不创建任何线程。
- 默认 CODEX_HOME 为主账号；如设置 `AGENTTRANSFER_CODEX_ACCEPTANCE_HOME`，则使用独立目录。
- T4 也可用 `AGENTTRANSFER_CODEX_ACCEPTANCE_PASSPORT` 指向现有 Passport。
