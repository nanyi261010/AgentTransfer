# 第九阶段补强：Overlay + Git Capture + 分层保真度

- 状态：在已完成的 Agent Passport v0 上补功能；A11 异机验收、最终 `verify.py` 仍暂停
- 前置：`docs/第九阶段AgentPassport开发书.md`、`docs/第九阶段真实源探测报告.md`
- 目标：把真实 Codex Passport 从“身份 + 会话 + 工具轨迹”补成“带任务/约束/可选工作区现场”的 Agent Passport
- 不做：TRAE detach、原生 Session 水合、系统提示词推断、逐次审批伪造、历史 Git 现场伪造

---

## 0. 一句话

**P2 做底座，P0 做主体，P1 做可选增强。**

- P2：分层保真度，先说清哪些层转了。
- P0：overlay，把 task / decisions / evidence / guard 合并进真实 Codex Passport。
- P1：`--capture-git`，可选捕获当前仓库快照，不冒充会话当时现场。

---

## 1. 现状

真实 Codex detach 已经能做到：

- `identity=source`
- `messages=full`
- `tool_calls=full`
- `model=known`

但仍然缺：

- `memory/task`、`memory/decisions`、`memory/evidence`、`policy/guard` 没有来源。
- `runtime_git=missing`；`--repo` 只校验 cwd，不捕获 Git 现场。
- `approvals=unknown`；没有 `fidelity.approvals`。
- `functionCallOutput` 未映射，但 `tool_calls=full` 容易被误读。
- `system_prompt/goals/capabilities` 不可读，`full_agent_transfer=false`。

结果：attach 到 TRAE 后，新宿主知道“聊过什么、调用过什么”，但不知道“当前任务是什么、哪些红线不能碰”。这不是完整 agent transfer。

---

## 2. 范围

### 做

1. **P2 分层保真度**：每层有 `status`、`source`、`missing`。
2. **P0 overlay**：`detach --source codex --handoff ...` 合并任务、决策、证据、规则、guard。
3. **P0 项目匹配**：overlay 与 Codex 会话的 repo/project 必须匹配；不匹配失败。
4. **P1 可选 Git 捕获**：`--capture-git` 读取当前仓库快照，标 `origin=current_repo_snapshot`。
5. **attach 报告**：按层报告 identity/conversation/tool_trace/runtime/memory/policy，并给出 warnings。
6. **兼容**：旧 `.agenttransfer`、阶段 8 guard、现有 114 个阶段 9 测试继续通过。

### 不做

- 不从消息推断 task/decisions；没有 overlay 就写 `missing`。
- 不伪造系统提示词、goals、capabilities、逐次审批。
- 不把当前仓库快照写成“会话当时现场”。
- 不承诺 TRAE detach；TRAE 源仍 `source_unavailable`。
- 不跑 A11，不跑最终 `verify.py`，不发布 0.7.0。
- 不改冻结测试、`data/reservations.json`、旧阶段断言。

---

## 3. 完成定义（DoD）

1. `detach --source codex --handoff <handoff>` 成功后，`memory/task.json`、`memory/decisions.json`、`memory/evidence.json`、`policy/rules.json`、`policy/guard.json` 存在且来源为 overlay。
2. overlay 与 Codex 会话 repo/project 不匹配时，命令失败 `project_mismatch`，不生成半成品 Passport。
3. 没有 overlay 时，`memory/policy=missing`，attach 报告出现 `memory_missing`、`policy_missing`。
4. `inspect --json` 输出分层保真度，不再只给一个 `full_agent_transfer` 布尔值。
5. `attach` 报告包含每层 `status/source`，以及 `warnings`；不能把 workspace attach 写成 native session。
6. `--capture-git` 默认关闭；开启后写 `runtime/git/`，标 `origin=current_repo_snapshot`、`captured_at`、`session_git_sha`、`current_head`、`historical_match`。
7. `historical_match=false` 时，attach 报告必须警告，不能声称“恢复到会话当时现场”。
8. `tool_results`、`approvals`、`unmapped_item_types` 单独记录；`functionCallOutput` 未映射必须可见。
9. 阶段 8 guard 回归、旧 `.agenttransfer` 流程、现有阶段 9 测试继续通过。
10. 不伪造任何字段；没有的写 `missing`/`unavailable`。

---

## 4. 分层保真度（P2）

### 4.1 `manifest.fidelity`

```json
{
  "identity": {
    "status": "source_metadata_only",
    "source": "codex_threads",
    "missing": ["system_prompt", "goals", "capabilities"]
  },
  "conversation": {
    "status": "full",
    "source": "thread_items.userMessage/agentMessage"
  },
  "tool_trace": {
    "status": "full",
    "source": "thread_items.commandExecution/mcpToolCall/fileChange",
    "unmapped_item_types": ["functionCallOutput", "reasoning", "subAgentActivity"]
  },
  "tool_results": {
    "status": "full",
    "source": "commandExecution.aggregatedOutput/mcpToolCall.result/fileChange.changes"
  },
  "approvals": {
    "status": "missing",
    "source": "no_item_level_decision",
    "thread_level": {
      "approval_mode": "on-request",
      "sandbox_policy": "managed"
    }
  },
  "runtime_git": {
    "status": "missing|current_repo_snapshot|legacy_materials",
    "source": "current_repo|legacy_bundle|none",
    "origin": "current_repo_snapshot",
    "historical_match": false
  },
  "runtime_env": {
    "status": "names_only",
    "source": "process_env_names"
  },
  "memory": {
    "status": "overlay|missing",
    "source": "handoff.json|none"
  },
  "policy": {
    "status": "overlay|missing",
    "source": "handoff.json|none",
    "guard_compiled": true
  },
  "system_prompt": {
    "status": "missing",
    "source": "unavailable"
  },
  "model": {
    "status": "known",
    "source": "threads.model"
  }
}
```

规则：

- 每层只能是 `full / partial / missing / unavailable`，不能空着。
- `tool_trace=full` 不自动等于 `tool_results=full`；分开写。
- `approvals` 没有逐次记录就写 `missing`，线程级策略放在 `thread_level`，不冒充逐次审批。
- `identity=source_metadata_only` 表示“身份元数据来自源”，不是“完整身份”。
- `full_agent_transfer` 由各层推导，保留兼容字段，但只能作为汇总，不得替代分层。

### 4.2 `inspect` 输出

```json
{
  "agent_id": "...",
  "layers": {
    "identity": "source_metadata_only",
    "conversation": "full",
    "tool_trace": "full",
    "tool_results": "full",
    "approvals": "missing",
    "runtime_git": "missing",
    "memory": "overlay",
    "policy": "overlay",
    "system_prompt": "missing",
    "model": "known"
  },
  "warnings": [
    "approvals_missing",
    "system_prompt_missing",
    "runtime_git_missing"
  ],
  "full_agent_transfer": false
}
```

---

## 5. Overlay（P0）

### 5.1 CLI

```powershell
python tools/passport.py detach --source codex --session <id> --handoff <handoff.json|.agenttransfer|dir> --out <passport-dir>
```

可选：

```powershell
--repo <repo>              # 校验 Codex 会话 cwd 与 overlay 项目
--allow-unknown-project    # overlay 缺少可比较项目字段时允许，但必须警告
--compile-guard            # 默认开启；失败时 policy=partial
```

### 5.2 合并内容

| Passport 路径 | 来源 | 规则 |
| --- | --- | --- |
| `memory/task.json` | `handoff.current_task` | 原样映射；不推断 |
| `memory/decisions.json` | `handoff.rules` | 保留 status、superseded、evidence_refs |
| `memory/evidence.json` | `handoff.rules[].evidence_refs` + 原文 | 原样复制；不补造 |
| `policy/rules.json` | `handoff.rules` | 与 memory 同源 |
| `policy/rules.md` | 渲染规则 | 可读视图 |
| `policy/guard.json` | 由 `guard.py` 编译 | 失败写 `policy=partial`，不伪造 |
| `project/handoff.json` | overlay 原件 | 标明 `project_source=overlay` |

不合并：

- 不把 overlay 的消息塞进 `session/turns.jsonl`；会话仍以 Codex 真实源为准。
- 不从 overlay 推断 Codex 的 agent 身份。
- 不把 overlay 的项目现场覆盖 `runtime/git`；Git 只由 legacy 或 `--capture-git` 产生。

### 5.3 项目匹配

匹配字段：

- Codex：`threads.cwd`、`threads.git_sha`、`threads.git_origin_url`、`threads.git_branch`。
- overlay：`git_scene.repository.remote_normalized`、`root_commit_sha`、`baseline_commit.sha`、`source_and_scope.project.project_key`。

判定：

| 情况 | 结果 |
| --- | --- |
| remote + root commit 都一致 | `verified`，允许合并 |
| 只有 cwd/realpath 一致 | `verified_by_cwd`，允许合并 |
| 有可比较字段但不一致 | `mismatch`，失败 `project_mismatch` |
| 没有可比较字段 | `unknown`；只有 `--allow-unknown-project` 才允许，并写警告 |
| overlay 无 git 信息 | `unknown`，同上 |

规则：

- `mismatch` 不生成半成品 Passport。
- `verified` 才写 `memory/policy=overlay`。
- `unknown` 写 `memory/policy=overlay`，但 `project_match=unknown`，attach 必须警告。
- 不把 lab-booking overlay 套到 `ct-codex-selftest` 这类不同项目上；测试要使用匹配的 overlay。

### 5.4 `manifest.overlay`

```json
{
  "source": "handoff.json",
  "handoff_id": "hl-...",
  "project_key": "...",
  "project_match": "verified|verified_by_cwd|unknown",
  "merged": ["task", "decisions", "evidence", "rules", "guard"],
  "guard": {
    "compiled": true,
    "check_count": 7,
    "error": null
  }
}
```

---

## 6. Git Capture（P1）

### 6.1 CLI

```powershell
python tools/passport.py detach --source codex --session <id> --capture-git --repo <repo> --out <passport-dir>
```

规则：

- `--capture-git` 默认关闭；没有它，`runtime_git=missing`。
- 只在 `--repo` 存在、是 Git 仓库、且与 Codex 会话 cwd/remote 可匹配时捕获。
- 只读：`git status --porcelain=v1`、`git diff --cached`、`git diff`、untracked 列表；不执行 `git apply`、不 reset、不写仓库。
- 复用现有 legacy 三层提取逻辑，写入 `runtime/git/`。
- `--repo` 不匹配时失败 `repo_mismatch`，不静默换仓库。

### 6.2 `runtime/git` 元数据

```json
{
  "schema_version": "agentpassport.runtime_git.v0",
  "status": "full|partial|unavailable",
  "source": "current_repo",
  "origin": "current_repo_snapshot",
  "captured_at": "2026-12-03T...",
  "session_git_sha": "238fd0...",
  "current_head": "238fd0...",
  "historical_match": true,
  "layers": {
    "staged": {"status": "full", "files": 1},
    "unstaged": {"status": "full", "files": 2},
    "untracked": {"status": "partial", "selected": 2, "excluded": 1}
  }
}
```

规则：

- `historical_match = session_git_sha == current_head`；任一未知则 `false`。
- `historical_match=false` 时，attach 报告必须写 `git_historical_match_false`，不能声称“恢复会话当时现场”。
- 当前仓库没有 dirty 内容时，仍写 `origin=current_repo_snapshot`，层状态 `full/empty`，不伪造补丁。
- 捕获失败写 `status=unavailable` 和原因；不退回 legacy 现场。

---

## 7. Attach 报告

### 7.1 字段

```json
{
  "passport_id": "...",
  "agent_id": "...",
  "target": "trae_workspace|generic",
  "native_session": false,
  "workspace_only": true,
  "same_model": false,
  "identity_continuity": "source_metadata_only|declared|unknown",
  "layers": {
    "identity": "source_metadata_only",
    "conversation": "full",
    "tool_trace": "full",
    "tool_results": "full",
    "approvals": "missing",
    "runtime_git": "current_repo_snapshot",
    "memory": "overlay",
    "policy": "overlay",
    "system_prompt": "missing",
    "model": "known"
  },
  "warnings": [
    "approvals_missing",
    "system_prompt_missing",
    "git_historical_match_false"
  ]
}
```

### 7.2 文案规则

| 条件 | 允许文案 | 禁止文案 |
| --- | --- | --- |
| `native_session=false` | “工作区已接上” | “原生 Session 已水合” |
| `memory=missing` | “任务/决策未迁移” | “Agent 已完整转移” |
| `policy=missing` | “约束未迁移” | “红线已生效” |
| `historical_match=false` | “当前仓库快照” | “恢复到会话当时现场” |
| `approvals=missing` | “逐次审批不可读” | “审批已恢复” |
| `system_prompt=missing` | “身份仅元数据” | “同一个 Agent 完整身份” |

---

## 8. 实施步骤

### S1：分层保真度（P2）

- 扩展 `manifest.fidelity` 为分层对象；保留旧字段兼容。
- `inspect` 输出 `layers` 和 `warnings`。
- `full_agent_transfer` 由各层推导，不再手写。
- 旧 Passport 读取时补默认 `missing`，不破坏现有测试。

验收：真实 Codex Passport 的 `layers` 正确；`approvals=missing`、`tool_results` 独立；旧测试通过。

### S2：Overlay 读取与项目匹配（P0）

- `detach` 增加 `--handoff`、`--allow-unknown-project`、`--compile-guard`。
- 读取 handoff；计算 `project_match`；`mismatch` 失败。
- 只做校验和 manifest.overlay，不写 memory/policy。

验收：匹配成功；错项目 `project_mismatch`；unknown 只有显式允许才通过。

### S3：Overlay 合并（P0）

- 写 `memory/task.json`、`decisions.json`、`evidence.json`。
- 写 `policy/rules.json`、`rules.md`；调用 `guard.py` 编译 `guard.json`。
- guard 编译失败写 `policy=partial`，不伪造。
- 不合并 overlay 消息到 session。

验收：overlay 后 inspect 显示 `memory/policy=overlay`；guard 回归通过。

### S4：Attach 报告分层

- attach 报告增加 `layers`、`warnings`。
- `workspace_only` 只在 trae workspace 为 true；generic 按实际。
- 文案矩阵按第 7.2 节；禁止“完整转移/原生 Session”。

验收：无 overlay 时有 `memory_missing/policy_missing`；有 overlay 时显示 overlay；旧 attach 测试通过。

### S5：Git Capture（P1）

- 增加 `--capture-git`；校验 repo 与会话 cwd/remote。
- 复用三层提取，写 `runtime/git/` 和元数据。
- `historical_match` 按 6.2；不伪造历史现场。
- 没有 `--capture-git` 时保持 missing。

验收：HEAD 一致时 `historical_match=true`；不一致时 false + 警告；仓库缺失时 missing。

### S6：回归与文档

- 跑阶段 9 全量测试、阶段 8 guard 回归、旧 `.agenttransfer` 流程。
- 更新真实源探测报告，附一次 overlay + capture-git 的真实结果。
- 不跑 A11，不跑最终 verify。

验收：全部开发测试通过；报告如实记录缺失项。

---

## 9. 测试矩阵

| ID | 用例 | 预期 |
| --- | --- | --- |
| T1 | Codex + 匹配 overlay | memory/policy=overlay；project_match=verified |
| T2 | Codex 无 overlay | memory/policy=missing；attach 警告 |
| T3 | Codex + 错项目 overlay | `project_mismatch`；不生成 Passport |
| T4 | Codex + unknown overlay | 仅 `--allow-unknown-project` 通过；警告 |
| T5 | overlay guard 编译 | policy/guard 存在；check_count 正确 |
| T6 | guard 编译失败 | policy=partial；不伪造 guard |
| T7 | 分层保真度 | identity/conversation/tool_trace/tool_results/approvals 分层正确 |
| T8 | functionCallOutput | `unmapped_item_types` 包含它；不补造 |
| T9 | capture-git HEAD 一致 | runtime_git=current_repo_snapshot；historical_match=true |
| T10 | capture-git HEAD 不一致 | historical_match=false；attach 警告 |
| T11 | 无 repo/非 Git | runtime_git=missing；不退回 legacy |
| T12 | attach 文案 | 无“完整转移/原生 Session 已水合” |
| T13 | 旧 .agenttransfer | 仍可打开/apply |
| T14 | 阶段 8 guard | 回归通过 |
| T15 | TRAE detach | 仍 source_unavailable |

---

## 10. 关键决策

| 编号 | 决策 | 理由 |
| --- | --- | --- |
| D1 | P2 先做 | 没有分层保真度，P0/P1 都会过度宣称 |
| D2 | Overlay 显式传入，不从消息推断 | 避免把猜测当决策 |
| D3 | 项目 mismatch 直接失败 | 防止 lab-booking 规则套到别的项目 |
| D4 | unknown 需显式允许 | 保留可用性，但必须留证据 |
| D5 | Git capture 默认关闭 | 当前仓库不一定等于会话当时现场 |
| D6 | `historical_match` 必须显式 | 不把当前快照冒充历史现场 |
| D7 | `full_agent_transfer` 只做汇总 | 产品要展示分层，不是二元结论 |
| D8 | approvals 缺失必须写 missing | 线程级策略不等于逐次审批 |
| D9 | TRAE detach 仍不支持 | 源不可读，不猜格式 |

---

## 11. 交付物

- `tools/passport.py`：fidelity 分层、overlay、`--capture-git`、attach 报告。
- `tools/passport_common.py`：如需，补 schema/路径工具。
- `tools/test_phase9_passport_s*.py`：新增 T1–T15 回归。
- `docs/第九阶段真实源探测报告.md`：追加一次 overlay + capture-git 的真实结果。
- 不生成 0.7.0，不覆盖旧 ZIP，不跑 A11/最终 verify。

---

## 12. 一句话验收

**能说清“哪些层转了、哪些层没转”，并且 attach 后新宿主真的拿到当前任务和红线，才算这次补强成功。**
