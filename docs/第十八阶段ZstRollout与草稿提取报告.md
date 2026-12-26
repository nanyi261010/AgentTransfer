# 第十八阶段 Zst Rollout 与任务/决策草稿提取报告

- 阶段：18 / 四步计划中的第三步
- 版本：0.9.1（0.9.0 的证据补丁版）
- 状态：本步完成；最终 `tools/verify.py` 已通过；A11 异机真人待做；未发布
- 日期：2026-12-05

## 1. 目标与结果

目标：读取 Codex `.jsonl.zst` rollout，复用现有解析补回 base/developer instructions 与工具结果，并提取带证据坐标的任务/决策/规则草稿；草稿不得自动写 canonical memory。

结果：

1. 选定方案 A（外部 zstd），未引入 Python `zstandard`，未打包 zstd 二进制。
2. 真实压缩 rollout 解压成功；压缩/解压哈希、记录数、行号、后端版本均有证据。
3. `.zst` 已接入 `load_codex_rollout`；无后端时 detach fail-closed，返回 `zstd_backend_unavailable`，不回退 legacy。
4. base instructions 在真实会话中补回；developer instructions 记录出现次数与去重引用；工具结果按 `call_id` 合并，未配对只计数。
5. 草稿写入 `session/extraction/`，纳入 Passport checksums；`memory/task.json`、`memory/decisions.json` 未被草稿改写，`full_agent_transfer=false`。
6. 旧 Passport 补提取只写 sidecar，返回 `passport_unchanged=true`。
7. 桌面可显示 zstd 后端状态、压缩样本、提取开关、草稿/证据/置信度，并导出选中草稿。
8. 0.9.0 源码包与 exe 已重建；回归通过；未运行 A11、未运行最终 `verify.py`、未发布。

## 2. 真实证据

### 2.1 zstd 后端与样本

证据文件：[zstd-probe.json](../dist/phase18/zstd-probe.json)

| 项 | 值 |
| --- | --- |
| 后端 | `external` |
| 路径 | `D:\Study\HBuilder\HBuilderX\plugins\hbuilder.zstd\bin\zstd.exe` |
| 版本 | `1.3.8` |
| 样本 | `C:\Users\<user>\.codex\sessions\2026\09\18\rollout-2026-09-18T23-16-17-01a0b516-fc08-7912-9c25-256d1a824ff3.jsonl.zst` |
| 压缩字节 | 19,958 |
| 解压字节 | 68,159 |
| 记录数 | 14 |
| 无效行 | 0 |
| 压缩 SHA-256 | `bbad04cf1dc72372ea0fc93554d646866ce25e2113523a96df13f8aed2e170c3` |
| 解压 SHA-256 | `b35b3c1395c3baf5fcc6ea4cfb82a43c76e77895a6714166aab52b7a95379a71` |
| 上限 | 压缩 256 MiB / 解压 512 MiB / 2,000,000 行 / 120 秒 |

说明：该 zstd 仅用于本机证据，不随项目分发。项目仍要求用户自行安装或指定 zstd。

### 2.2 rollout 探针与权威性

证据文件：[rollout-probe.json](../dist/phase18/rollout-probe.json)

- `status=available`，`source=rollout_jsonl_zst`，`compressed=true`。
- base instructions 17,730 字符；developer instructions 4 次出现。
- SQLite `updated_at_ms` 与 rollout 最后时间相差 0 秒，`authority.reason=authoritative`。
- 探针不输出指令或消息正文。

### 2.3 真实 detach

证据文件：[real-zst-detach-5.json](../dist/phase18/real-zst-detach-5.json)，Passport：[real-zst-passport-5](../dist/phase18/real-zst-passport-5)

| 项 | 值 |
| --- | --- |
| 源哈希 | before = after = `bbad04cf...`，`unchanged=true` |
| turn_count | 1 |
| checksums_verified | 22 |
| `full_agent_transfer` | `false` |
| base instructions | `status=full`，17,730 字符，`memory/system_prompt.md` |
| developer instructions | `status=full`，4 次出现 / 1 个唯一内容 |
| system_prompt 保真度 | `partial`（缺 agent 身份、目标、能力） |
| drafts | `status=draft`，`canonical=false`，任务 1 / 决策 0 / 规则 0 |
| 草稿文件 | `session/extraction/drafts.json`、`drafts.md`、`extraction-report.json` |

真实会话的 `thread => rollout_path` 指向缺失的 `.jsonl`，实际文件为同路径 `.jsonl.zst`；fallback 生效。该会话没有 `function_call_output`，所以本次真实的工具结果补回为 0；R2 用合成 `.zst` 验证了配对成功与 orphan 计数。

草稿证据：`draft-task-0001`，`task_kind=current`，`confidence=medium`，`line=9`，`quote` 与源行一致。

真实 sidecar：对 `real-zst-passport-5` 运行 `extract-drafts --out dist/phase18/real-zst-sidecar-integrity`，退出码 0；`passport_unchanged=true`，Passport 目录哈希 before = after = `6af13876...`。新增的 `passport_hash_before` / `passport_hash_after` 已持久化在 `session/extraction/extraction-report.json`，不再只是命令行断言。

### 2.5 0.9.1 证据补丁

- 新增 `passport_common.tree_sha256`；sidecar 报告现在持久化 `passport_unchanged`、`passport_hash_before`、`passport_hash_after`、`canonical_memory_unchanged`。
- 补丁后重新构建：源码包 `956815d8...`，exe `65ae9c5d...`，exe 包 `ebcf1875...`；`--version` 为 0.9.1。
- 最终 `python tools/verify.py` 退出码 0，输出 `ALL CHECKS PASSED`；日志：`dist/final-verify-0.9.1.log`。
- A11 预检已生成：`dist/a11/preflight-0.9.1.json`、`dist/a11/A11-验收记录-0.9.1.md`；A11 仍需异机真人执行，未标通过。

## 3. 代码改动

| 文件 | 改动 |
| --- | --- |
| `tools/zstd_backend.py` | 新增：stdio/external 后端探测、版本校验、固定参数、无 shell、超时、压缩/解压/行数上限、JSONL 行号解析 |
| `tools/draft_extract.py` | 新增：user/assistant 消息识别、任务 current/next/superseded、决策 decided/proposed、规则候选、证据绑定、去重、20/20/3 上限、rules_version；sidecar 持久化 Passport 目录哈希 |
| `tools/passport_common.py` | 新增 `tree_sha256`，用于前后目录哈希 |
| `tools/passport.py` | `.zst` 读取、压缩/解压哈希、`.jsonl` 缺失时 `.zst` fallback、权威性、detach 源哈希、`--zstd`/`--extract-drafts`、`probe-zstd`/`probe-rollout`/`extract-drafts` |
| `tools/agenttransfer_host.py` | detach-env 返回 zstd 状态与压缩样本；detach-start 接收 `zstd`/`extract_drafts`；结果带草稿文档与 Markdown |
| `app/host/index.html` / `host.js` / `host.css` | zstd 状态与选择、提取开关、草稿列表/证据/置信度、选中导出、无后端禁用与提示 |
| `tools/test_zstd_backend.py` | Z1–Z7 共 9 项 |
| `tools/test_draft_extract.py` | D1–D7、U3 共 9 项 |
| `tools/test_phase18_zst_rollout.py` | R1–R3、P1、U1–U3、无后端 fail-closed 共 6 项 |
| `tools/test_phase11_passport_rollout.py` | 将旧的 `compressed_rollout_unavailable` 断言更新为 `zstd_backend_unavailable` fail-closed |
| `tools/build_phase8_package.py` / `build_desktop_exe.py` / `desktop_app.py` | 版本 0.9.0；加入 `zstd_backend.py`、`draft_extract.py`；不打包 zstd 二进制 |
| `docs/ZstRollout与草稿提取使用说明.md` | 新增后端安装/选择、CLI、错误码、草稿核对说明 |

## 4. 测试与回归

| 套件 | 结果 |
| --- | --- |
| `test_zstd_backend.py` | 9/9 OK（Z1–Z7） |
| `test_draft_extract.py` | 9/9 OK（D1–D7、U3） |
| `test_phase18_zst_rollout.py` | 6/6 OK（R1–R3、P1、U1–U3、fail-closed） |
| `test_phase17_desktop_detach.py` | 8/8 OK |
| `test_phase16_claude_adapter.py` | 15/15 OK |
| `test_phase11_passport_rollout.py` | 14/14 OK |
| `test_phase9_passport_s7.py` | 6/6 OK |
| `test_phase9_passport_s13_host_accept.py` | 9/9 OK |
| `test_phase8_guard.py` | 21/21 OK |

说明：以上为实际运行的 unittest 用例数；开发书中的“phase 16 30 项 / phase 17 21 项”按原测试文件的断言口径统计，本报告只列本次实际执行结果。

## 5. 构建

| 产物 | 值 |
| --- | --- |
| 源码包 | `dist/desktop/AgentTransfer-0.9.1.zip`，439,251 bytes，SHA-256 `956815d8b84e18a325d4a62f328183f31df555137f7c17bf4f26753d1e22301d` |
| exe | `dist/desktop/AgentTransfer-0.9.1/AgentTransfer.exe`，21,798,269 bytes，SHA-256 `65ae9c5d4f722f6e1bf5628ea9e862391930326f2d5843f0de8802503c384f33`，`--version` 输出 `0.9.1` |
| exe zip | `dist/desktop/AgentTransfer-0.9.1-exe.zip`，21,489,685 bytes，SHA-256 `ebcf1875db12ad61839642678e9200f53da04b1d70c3c2d0107edbdcaea22a74` |
| 包清单 | 含 `tools/zstd_backend.py`、`tools/draft_extract.py`、`ui/host.js` |
| zstd 二进制 | 未打包 |

## 6. 与开发书的差异与限制

1. 开发书 §5.5 规定任务/决策各最多 20 条；本实现按 20/20 执行，规则候选额外限制为 3 条（开发书未规定规则上限）。超出时保留最后出现的条目并写 limitation。
2. 开发书提到 `proposed` 决策；本实现用 `decision.status=proposed|decided` 表达，未额外生成“方案对比”条目，只标记为 proposed/low。
3. 桌面导出为“选中草稿”，导出物不是 handoff；没有“一键写入 handoff”，符合开发书 §5.6。
4. 真实会话没有工具输出，因此真实工具结果补回为 0；R2 的合成测试覆盖了合并与 orphan。
5. 方案 A 依赖用户安装 zstd；没有后端时 `.zst` 会话不可用，这是刻意 fail-closed。
6. 最终 `tools/verify.py` 已通过（`ALL CHECKS PASSED`）；A11 仍需异机真人执行，报告不声称 A11 通过；未发布；本报告不声称完整 agent 转移。

## 7. 验收对应

| 开发书完成定义 | 状态 |
| --- | --- |
| 后端选定且有真实解压证据；无后端 fail-closed | 完成 |
| `.zst` 复用现有解析，按实际内容补回，不夸大 | 完成（真实 base instructions 补回；工具结果如实为 0） |
| 草稿带证据坐标、置信度、规则版本；无证据不输出 | 完成 |
| 草稿不自动写 canonical memory；旧 Passport 只写 sidecar | 完成 |
| 桌面显示后端状态、提取开关、草稿/证据并导出选中项 | 完成 |
| 回归通过；最终 verify 通过；A11 异机真人待做；未发布 | 完成（A11 未标通过） |
