# Zst Rollout 与草稿提取使用说明（0.9.5）

本说明对应 AgentTransfer 0.9.5 的 Codex `.jsonl.zst` rollout 读取与任务/决策/规则草稿提取。能力是离线、只读、可复核的：解压不改源文件，草稿不写 canonical memory。

## 1. 前置条件：zstd 后端

项目不打包 Python `zstandard`；自 0.9.5 起随包携带 Windows x64 的 `zstd.exe`（`tools/zstd/zstd.exe`，单文件 exe 内置）。按以下顺序选择后端：

1. Python `compression.zstd`（仅 Python 3.14+ 存在时自动使用）。
2. 显式配置的外部 `zstd`：
   - 界面“zstd 解压后端”输入框或“选择 zstd”；
   - CLI `--zstd <path>`；
   - 环境变量 `AGENTTRANSFER_ZSTD`、`ZSTD_BIN`、`ZSTD`。
3. 随包 `zstd.exe`（Windows；源码包在 `tools/zstd/`，exe 内置在解包目录 `zstd/`）。
4. PATH 中的 `zstd`。
5. 都没有：返回 `zstd_backend_unavailable`。

外部二进制会被校验：

- 版本必须 `>= 1.3.0` 且 `< 3.0.0`。
- 固定参数：`zstd -d -c --no-progress <file>`。
- `shell=False`，不拼接命令，不接收额外参数。
- 压缩文件上限 256 MiB，解压上限 512 MiB，行数上限 2,000,000，超时 120 秒。
- 超时或超限会终止进程并返回错误，不保留半截结果。

没有后端时，压缩 rollout 的 detach 会 fail-closed，不会回退 legacy，也不会生成不完整 Passport。

## 2. 只读探针

```powershell
python tools\passport.py probe-zstd `
  --zstd D:\tools\zstd.exe `
  --sample C:\Users\me\.codex\sessions\...\rollout-....jsonl.zst `
  --out dist\phase18\zstd-probe.json
```

输出包含后端 kind/path/version、压缩与解压 SHA-256、记录数、无效行、行号与上限。没有后端时 `status=unavailable`，退出码 2。

```powershell
python tools\passport.py probe-rollout `
  --session <codex-thread-id> `
  --codex-home C:\Users\me\.codex `
  --zstd D:\tools\zstd.exe `
  --out dist\phase18\rollout-probe.json
```

`--rollout` 可直接指定文件；省略时用 `--session` 从 SQLite 解析。探针只输出字段、计数、哈希和权威性，不输出指令或消息正文。

权威性比较：

| 结果 | 含义 |
| --- | --- |
| `authoritative` | rollout 最后时间不落后 SQLite（容差 120 秒） |
| `rollout_behind_sqlite` | rollout 落后 SQLite，只补它确实包含的内容；detach 记 `rollout_not_authoritative` |
| `rollout_timestamp_missing` | 无法从 rollout 读取时间，不宣称完整 |
| `sqlite_unavailable` | SQLite 不可用，无法比较 |

## 3. 带压缩 rollout 的 detach

```powershell
python tools\passport.py detach `
  --source codex `
  --session <codex-thread-id> `
  --codex-home C:\Users\me\.codex `
  --zstd D:\tools\zstd.exe `
  --extract-drafts `
  --out D:\exports\my-passport
```

行为：

- `.jsonl` 与 `.jsonl.zst` 使用同一套解析；`.zst` 的 `source` 为 `rollout_jsonl_zst`。
- SQLite 的 `rollout_path` 指向缺失的 `.jsonl` 时，会自动尝试同路径的 `.jsonl.zst`。
- `source_hashes` 记录 rollout 路径、解压前哈希、解压后哈希和 `unchanged`。
- `memory/instructions.json` 记录 base/developer 指令状态；只有 rollout 真有 base instruction 时 `base.status` 才为 `full`。
- 工具结果按 `call_id` 合并；未配对结果只计数，不伪造 turn。
- 草稿写到 `session/extraction/`，并纳入 Passport checksums。
- `memory/task.json`、`memory/decisions.json` 不会被草稿改写，`full_agent_transfer` 不会因草稿提升。

## 4. 草稿文件与结构

```text
<passport>/session/extraction/
  drafts.json
  drafts.md
  extraction-report.json
```

`drafts.json` 关键字段：

```json
{
  "schema_version": "agentpassport.drafts.v0",
  "rules_version": "draft-rules.v1",
  "status": "draft",
  "canonical": false,
  "items": [
    {
      "id": "draft-task-0001",
      "kind": "task",
      "task_kind": "current",
      "status": "draft",
      "confidence": "medium",
      "text": "...",
      "evidence": [
        {
          "line": 9,
          "record_ordinal": 8,
          "record_type": "response_item",
          "payload_type": "message",
          "role": "user",
          "quote": "...",
          "call_id": null
        }
      ]
    }
  ]
}
```

规则：

- `task`: `task_kind` 为 `current`、`next` 或 `superseded`。最后一条用户请求为 current；被后续改口覆盖的旧请求降为 low/superseded；助手显式列表项为 next/low。
- `decision`: `status` 为 `decided` 或 `proposed`。只有“决定/采用/改为/改成/不再/约定/同意/批准”等显式选择才标 decided；只有方案对比时标 proposed/low。
- `rule`: 只从用户消息中的明确规则词提取。
- 每条草稿至少一条证据，`line` 是解压后 rollout 的 1-based 物理行号；`quote` 最多 300 字符。
- 空白归一化后去重；超过上限时按最后出现优先保留，并写 `task_limit_reached` / `decision_limit_reached` / `rule_limit_reached`。
- 上限：任务 20、决策 20、规则 3。
- 没有达到阈值的候选会写 limitation；这表示规则未命中，不表示来源没有任务。

## 5. 旧 Passport 补提取（sidecar）

```powershell
python tools\passport.py extract-drafts `
  --passport D:\exports\old-passport `
  --zstd D:\tools\zstd.exe `
  --out D:\exports\old-passport.extraction
```

- 只写 sidecar 目录，不修改原 Passport 的 `manifest.json`、`agent.json`、checksums 或 `memory/`。
- 返回 `passport_unchanged=true`。
- 不传 `--out` 时默认 `<passport>.extraction`。

## 6. 桌面操作

1. 打开“从会话剥离 Agent”，选择 Codex。
2. 在“zstd 解压后端”选择或填写 `zstd.exe`，点“刷新会话”。
3. 状态显示后端版本和压缩样本结果；没有后端时“提取草稿”复选框禁用，并提示安装 zstd。
4. 选择会话与输出目录，勾选“提取任务 / 决策 / 规则草稿”。
5. 开始剥离；成功后“草稿（未确认）”区域显示：
   - 规则版本、任务/决策/规则计数；
   - 条目类型、置信度、current/next/superseded、decided/proposed；
   - 证据行号、记录类型、角色和 quote；
   - “导出全部草稿（Markdown/JSON）”。

草稿是候选，不会自动写入任务/决策；没有证据或置信度低的条目请人工核对；解压只读，不改源 rollout。导出物不是合法 handoff。

## 7. 错误码

| 错误码 | 含义 | 处理 |
| --- | --- | --- |
| `zstd_backend_unavailable` | 没有可用后端 | 安装 zstd 并指定路径 |
| `unsupported_rollout_format` | 文件不是 zstd 或扩展名不支持 | 检查文件 |
| `rollout_corrupt` | 解压失败、截断或非法 UTF-8 | 重新导出 rollout |
| `rollout_too_large` | 超过压缩/解压/行数上限 | 拒绝该文件，不生成草稿 |
| `rollout_timeout` | 解压超时，进程已终止 | 检查文件或提高机器性能 |
| `rollout_missing` | rollout 不存在 | 检查 Codex home / 路径 |
| `rollout_not_authoritative` | rollout 落后 SQLite | 只使用已有内容，看报告差异 |
| `draft_extraction_failed` | 草稿失败但 Passport 已发布 | 看 probe limitations |
| `evidence_mismatch` | 证据无法在源行复核（保留错误码；规则提取按构造绑定证据，正常不触发） | 检查源 rollout 是否被替换 |

## 8. 限制

- 自 0.9.5 起随包内置 Windows x64 `zstd.exe`（BSD-3-Clause，来源与哈希见 `tools/zstd/SOURCE.json`）；macOS/Linux 仍需自行安装 zstd 或使用 Python 3.14。
- 不使用 Python `zstandard`。
- 草稿是规则提取，不调用模型，不保证语义完整。
- 解压只读；不写 Codex 数据、不改 SQLite。
- 本能力不等于完整 agent 转移；`full_agent_transfer` 仍按各层真实状态计算。
