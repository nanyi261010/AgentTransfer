# 第九阶段：Agent Passport v0（detach / attach）开发书

- 状态：方向修正版；A11 异机验收、最终 `verify.py` 发布检查暂停
- 产品对象：Agent，不是项目
- 本阶段目标：把现有“项目交接包”降为 Passport 的子模块，补上 agent 身份、会话拓扑、运行时和 detach/attach
- 不做：Codex 原生会话水合、TRAE 原生聊天 Session 注入、`.trae/rules` 自动加载；这些必须实测后才能宣称

---

## 0. 一句话

把 agent 从 Codex / TRAE 这类宿主里剥离成 `.passport`，再 attach 到目标宿主继续；项目/仓库只是 agent 的工作现场。

**剥离 = detach；转移 = attach。**

---

## 1. 当前代码的问题

现有代码是“项目交接包”，不是 Agent Passport：

- 顶层是 `handoff.json`，只有 `current_task / rules / git_scene`，没有 agent 身份、会话拓扑、运行时。
- `message` 只有 `role + text + native_ref`，没有工具调用参数、工具结果、审批状态。
- `apply` 恢复 Git worktree 和材料，不恢复 agent。
- `instructions.md` 是“复制到新的 TRAE 会话”，等于生成一个新接手 AI。
- `open_trae` 只是打开工作区，不水合会话。
- host API 是 `bundle/receive/accept` 项目生命周期，没有 `agent/detach`、`agent/attach`。

阶段 8 的 guard、evidence、rules 不是白做：它们是 Passport 的 `policy`、`memory` 子模块。问题只是它们被放到了产品中心。

---

## 2. 范围与非范围

### 本阶段做

1. `AgentPassport v0` 目录与 schema。
2. `detach`：把现有 `.agenttransfer` 或真实 Codex/TRAE 会话转成 `.passport`。
3. `attach`：把 `.passport` 恢复到 TRAE 工作区或通用目标。
4. `agent.json`：身份、角色、目标、来源宿主、模型信息、能力。
5. `session/turns.jsonl`：消息 + 工具调用 + 工具结果 + 审批。
6. `runtime/`：Git 现场、环境变量名、进程/打开文件/终端历史的“可用/不可用”事实。
7. `memory/`：任务、决策、证据、历史索引。
8. `policy/`：规则、guard。
9. `project/`：现有 handoff 作为项目现场投影。
10. 旧 `.agenttransfer` 兼容导入。

### 本阶段不做

- 不宣称 Codex 原生 Session 重建；没有实测就不写。
- 不宣称 TRAE 原生聊天 Session 注入；v0 只做 workspace attach。
- 不把 `.trae/rules`/`.cursorrules` 自动注入当成已完成；需要单独实测。
- 不跑 A11，不跑最终 `verify.py`，不发布 0.7.0。
- 不修改冻结测试、`data/reservations.json`、旧阶段断言。

---

## 3. 完成定义（DoD）

1. 生成 `.passport`，包含 `manifest.json`、`agent.json`、`session/turns.jsonl`、`memory/`、`runtime/`、`policy/`、`project/`。
2. `detach --source legacy` 能把现有 `.agenttransfer` 包成 Passport；`agent.identity_source=legacy_unknown`，`fidelity.tool_calls=missing`，不伪装成完整 agent。
3. `detach --source codex|trae` 只有在真实读取到源数据时才成功；读不到返回 `source_unavailable`，不静默降级、不编造。
4. `inspect` 能显示：agent_id、来源宿主、消息数、工具调用数、运行时保真度、缺失字段。
5. `attach --target trae_workspace` 能恢复项目/运行时、生成 materials、打开 TRAE 工作区；报告必须写 `native_session=false`、`same_model=false/true`、`workspace_only=true/false`。
6. `attach --target generic` 能生成可移植上下文，不绑定任何宿主。
7. 旧 `.agenttransfer` 仍可打开和 apply；新 Passport 不破坏旧流程。
8. guard/evidence/rules 在 `policy/`、`memory/` 下继续工作；阶段 8 回归通过。
9. 所有“不可用”字段必须显式记录，不能留空让读者猜。
10. 本阶段只跑开发测试；A11 和最终 verify 仍挂起。

---

## 4. Passport 目录

```text
<name>.passport/
  manifest.json
  agent.json
  session/
    turns.jsonl
    tool_results/          # 可选；大结果按 sha256 落文件
    summary.md             # 可选；只读摘要，不是唯一真相
  memory/
    system_prompt.md       # 可选；源不暴露时写 unavailable
    task.json
    decisions.json
    evidence.json
    history_index.json
  runtime/
    git/
      baseline.json
      staged.patch
      unstaged.patch
      untracked/
    env.json
    processes.json
    open_files.json
    terminal.json
  policy/
    rules.json
    guard.json
    rules.md
  project/
    handoff.json
    handoff.md
    evidence.md
    instructions.md
```

约束：

- `.passport` 是目录；打包版是 `.agentpassport.zip` 或 `.agentpassport` 文件，内部根目录固定。
- 旧 `.agenttransfer` 只作为输入；不要求旧包改名。
- 不存密钥、token、完整环境变量值；`env.json` 只存变量名和是否设置。
- `session/tool_results/` 存大结果时用 sha256 命名；`turns.jsonl` 只放摘要和引用。

---

## 5. 核心契约

### 5.1 `manifest.json`

```json
{
  "passport_version": "agentpassport.v0",
  "passport_id": "ap-20261201-...",
  "created_at": "2026-12-01T12:00:00+08:00",
  "source": {
    "kind": "legacy|codex|trae|manual",
    "tool": "Codex",
    "product": "Codex 桌面端",
    "version": "26.1120.6357.0"
  },
  "fidelity": {
    "identity": "source|legacy_unknown",
    "messages": "full|partial|missing",
    "tool_calls": "full|partial|missing",
    "runtime_git": "full|partial|missing",
    "runtime_env": "names_only|missing",
    "system_prompt": "full|missing",
    "model": "known|unknown"
  },
  "checksums": {
    "session/turns.jsonl": "sha256:...",
    "memory/decisions.json": "sha256:...",
    "runtime/git/staged.patch": "sha256:..."
  }
}
```

### 5.2 `agent.json`

```json
{
  "agent_id": "agent-...",
  "display_name": "实验室预约 Agent",
  "role": "implementation",
  "goals": ["完成同一仪器冲突校验"],
  "source_host": {
    "tool": "Codex",
    "product": "Codex 桌面端",
    "version": "26.1120.6357.0"
  },
  "model": {
    "provider": "unknown",
    "name": "unknown",
    "known": false
  },
  "system_prompt_ref": null,
  "capabilities": ["read_files", "edit_files", "run_shell"],
  "identity_source": "source|legacy_unknown|generated"
}
```

规则：

- 源不提供 `agent_id` 时，可以生成，但 `identity_source=generated`，不能声称“原生身份”。
- 源不提供模型信息时，`model.known=false`，不要猜。
- 源不提供 system prompt 时，`system_prompt_ref=null`，`fidelity.system_prompt=missing`。
- 不把项目名当成 agent 名；`display_name` 可以来自源标题，但要标 `display_name_source`。

### 5.3 `session/turns.jsonl`

每行一个 turn：

```json
{
  "turn_id": "T-0001",
  "ordinal": 1,
  "source_id": "codex-desktop",
  "session_id": "01a2...",
  "role": "assistant",
  "created_at": "2026-12-01T12:00:00+08:00",
  "content": "我先检查现有实现。",
  "tool_calls": [
    {
      "call_id": "call-001",
      "name": "shell",
      "arguments": {"command": "git status --short"},
      "status": "ok",
      "exit_code": 0,
      "result_excerpt": " M app/booking.py",
      "result_ref": null,
      "approval": "none"
    }
  ],
  "native_ref": {"kind": "rollout_ordinal", "value": "12"},
  "fidelity": "full|partial|missing"
}
```

规则：

- `content` 和 `tool_calls` 至少有一个；二者都空是非法 turn。
- 工具结果只存摘要；大结果写入 `session/tool_results/<sha256>.txt`，`result_ref` 指向相对路径。
- `approval` 只允许 `none`、`user_approved`、`denied`、`unknown`。
- 源只给文本、没有工具调用时，`tool_calls=[]`，`fidelity=partial`，并在 `manifest.fidelity.tool_calls=missing`。
- 不把 assistant 的自然语言总结当成工具调用；不补造 `call_id`。

### 5.4 `memory/`

- `task.json`：当前任务、状态、已完成/剩余、允许路径、冻结测试、验证命令。
- `decisions.json`：规则、状态、`superseded_by_rule_id`、证据引用。
- `evidence.json`：证据原文 + `code_refs` / `command_refs` / `diff_refs`。
- `history_index.json`：按需检索索引；不是默认注入内容。
- `system_prompt.md`：可选；源不暴露时不要生成假提示词。

### 5.5 `runtime/`

- `git/`：复用现有三层补丁、baseline、untracked 原始字节；这是当前最强的一块。
- `env.json`：

```json
{
  "names": ["PATH", "VIRTUAL_ENV", "PYTHONPATH"],
  "values_stored": false,
  "unavailable": ["完整环境变量值出于安全不保存"]
}
```

- `processes.json`：只记录明确可见的长运行开发进程（name、pid、cwd、started_at）；看不到就写 `unavailable`。
- `open_files.json`：源不暴露就写 `unavailable`，不要猜。
- `terminal.json`：源不暴露就写 `unavailable`；不要伪造历史命令。

### 5.6 `policy/` 与 `project/`

- `policy/rules.json`、`policy/guard.json`：复用现有规则/守卫。
- `project/`：现有 `handoff.json`、`handoff.md`、`evidence.md`、`instructions.md` 原样迁入，作为项目现场投影。
- Passport 可以只有 `project/`（legacy 导入），但必须标 `fidelity.identity=legacy_unknown`。

---

## 6. 保真度与声明规则

这是本阶段最重要的产品约束。

| 事实 | 允许声明 | 禁止声明 |
| --- | --- | --- |
| 只有 legacy handoff | 项目现场已迁移；会话/工具调用缺失 | “完整 agent 已转移” |
| 有消息、无工具调用 | 会话文本已迁移 | “会话拓扑完整” |
| 有工具调用、无结果 | 调用记录已迁移，结果缺失 | “工具状态完整” |
| 有 Git 现场、无 env/process | 工作区已恢复 | “运行时完整恢复” |
| 目标端只打开工作区 | workspace attach | “原生 Session 已水合” |
| 目标模型不同/未知 | 同一 agent 身份（若 agent_id/system prompt 保留） | “同一个模型实例” |

`attach` 报告必须包含：

```json
{
  "agent_id": "...",
  "target": "trae_workspace|generic",
  "native_session": false,
  "workspace_only": true,
  "same_model": false,
  "identity_continuity": "declared|legacy_unknown|unknown",
  "fidelity": { "...": "..." },
  "warnings": ["tool_calls_missing", "system_prompt_missing"]
}
```

---

## 7. CLI 与宿主 API

### 7.1 CLI

```powershell
python tools/passport.py detach --source legacy --bundle <bundle-or-handoff> --out <passport-dir>
python tools/passport.py detach --source codex --session <id> --repo <repo> --out <passport-dir>
python tools/passport.py detach --source trae --session <id> --repo <repo> --out <passport-dir>
python tools/passport.py inspect --passport <passport-dir>
python tools/passport.py verify --passport <passport-dir>
python tools/passport.py attach --passport <passport-dir> --target trae_workspace --repo <repo> --workspace-root <dir> [--open]
python tools/passport.py attach --passport <passport-dir> --target generic --out <dir>
```

规则：

- `--source codex|trae` 必须经过真实适配器；源不可用返回 `source_unavailable`，不自动降级到 legacy。
- `--source legacy` 可以成功，但必须写 `legacy_unknown` 和缺失字段。
- `attach` 复用现有隔离 worktree/apply 逻辑；不重置 B 原仓库。
- `attach --target trae_workspace` 只打开工作区时，`native_session=false`、`workspace_only=true`。
- `attach --target generic` 写 `AGENT_CONTEXT.md`、`session/summary.md`、`runtime/README.md`；不调用任何宿主。

### 7.2 宿主 API（v0）

保留旧路由，新增别名，避免一次性破坏：

```text
passport/open      -> 读取 .passport 或旧 .agenttransfer
passport/inspect   -> 身份、会话数、工具调用数、保真度
passport/attach    -> 恢复并生成 attach-report
passport/state     -> 当前 attach 状态
```

旧 `bundle/open`、`receive/*`、`accept/*` 可以保留为 legacy 别名；页面文案先改成“Agent Passport / 接上 Agent”，但底层不强行重写。

---

## 8. 实施步骤

### S1：Passport 目录与 schema

- 新增 `schema/agentpassport.v0.schema.json` 或分文件 schema：`manifest`、`agent`、`turn`。
- 新增 `tools/passport_common.py`：路径规则、原子写、sha256、JSONL 读写。
- 旧 handoff schema 不动；Passport 是外层容器。
- 旧 `.agenttransfer` 可被读取并映射到 `project/`。

验收：schema 校验通过；legacy 映射生成 `project/`；空 Passport 被拒绝。

### S2：agent.json 与 manifest

- `detach --source legacy` 生成 `agent.json`，`identity_source=legacy_unknown`。
- `manifest.fidelity` 如实写：`identity=legacy_unknown`、`tool_calls=missing`、`system_prompt=missing`、`model=unknown`。
- `inspect` 输出人类可读摘要和 JSON。
- 不把项目名、显示名伪装成 agent 身份。

验收：legacy 包 detach 后 inspect 能看到缺失字段；没有“完整转移”字样。

### S3：session/turns 与真实来源

- legacy：把 `source_and_scope.sources[].sessions[].messages` 转成 turns；`tool_calls=[]`，`fidelity=partial`。
- codex/trae：先做只读探测，确认真实存储位置和字段；读不到就 `source_unavailable`。
- 不写死未验证的 SQLite 列/JSONL 字段；适配器必须记录 `verified_fields` 和 `limitations`。
- 工具调用/结果/审批按 5.3 写；没有就写缺失，不补造。

验收：legacy 会话可 inspect；真实源可用时工具调用计数正确；不可用时明确失败。

### S4：runtime

- 复用现有 Git 三层恢复，迁入 `runtime/git/`。
- 新增 `env.json`（只存变量名）、`processes.json`、`open_files.json`、`terminal.json`。
- 看不到的运行时事实写 `unavailable`，不猜。
- attach 时恢复 Git；env/process/open files 只展示，不自动重放命令。

验收：Git 现场恢复成功；env 只含变量名；缺失项在 inspect 中可见。

### S5：memory 与 policy

- 把 rules/evidence/task 迁入 `memory/`；guard/rules.md 迁入 `policy/`。
- 保留现有 `render_evidence_md`、`render_instructions_md`，但输出到 `memory/`/`project/`，不再作为产品中心。
- 旧 `.agenttransfer` 的 guard/evidence 逻辑继续可用。

验收：guard 回归通过；evidence 仍可打开；旧流程不破坏。

### S6：attach

- `attach --target generic`：写 `AGENT_CONTEXT.md` + `session/summary.md` + `runtime/README.md`。
- `attach --target trae_workspace`：复用现有 worktree/apply，生成 materials，打开 TRAE；报告 `native_session=false`。
- attach 报告包含 agent_id、fidelity、same_model、workspace_only、warnings。
- 不创建 TRAE 原生聊天 Session；不宣称已创建。

验收：generic attach 可读；TRAE workspace attach 能打开工作区；报告字段完整。

### S7：宿主/UI 与兼容

- 页面文案从“选择交接包/接手项目”改成“选择 Agent Passport / 接上 Agent”。
- 保留旧 `.agenttransfer` 入口，标“legacy 项目包”。
- `passport/inspect` 显示保真度；缺失项用黄色提示，不隐藏。
- 旧 0.6.0 包仍能打开；不覆盖旧 ZIP。

验收：新文案不出现“完整 agent 已转移”；legacy 包仍可打开；旧测试通过。

---

## 9. 开发测试

| ID | 用例 | 预期 |
| --- | --- | --- |
| T1 | legacy detach | 生成 Passport；identity=legacy_unknown；tool_calls=missing |
| T2 | inspect | 显示消息数、工具调用数、缺失字段 |
| T3 | codex/trae 源不可用 | `source_unavailable`，不降级 |
| T4 | 真实源可用 | turns 含 tool_calls；verified_fields 有记录 |
| T5 | runtime Git | 三层恢复与现有 apply 一致 |
| T6 | env.json | 只有变量名，没有值 |
| T7 | generic attach | 生成 AGENT_CONTEXT/summary/runtime README |
| T8 | trae_workspace attach | 恢复工作区并打开；native_session=false |
| T9 | 保真度报告 | same_model/workspace_only/identity_continuity 真实 |
| T10 | 旧 .agenttransfer | 仍可打开和 apply |
| T11 | guard 回归 | 阶段 8 测试仍通过 |
| T12 | 禁止伪造 | 扫描输出，不出现“完整转移/原生 Session 已水合” |

---

## 10. 关键决策

| 编号 | 决策 | 理由 |
| --- | --- | --- |
| D1 | Passport 是外层容器，handoff 降为 `project/` | 保留阶段 2–8 成果，不推倒重来 |
| D2 | `legacy` 可以成功，但必须标 `legacy_unknown` | 让旧包可用，但不冒充完整 agent |
| D3 | 真实源不可用就失败 | 不编造 Codex/TRAE 会话格式 |
| D4 | `attach` v0 只做 workspace/generic | 没有实测前不宣称原生 Session 水合 |
| D5 | `same_model` 默认 false | 跨宿主模型通常不同，不能冒充同一实例 |
| D6 | 不可用字段显式写 `unavailable` | 让接手者知道缺什么，而不是猜 |
| D7 | 阶段 9 不做 `.trae/rules` 自动加载 | 未实测，不写“已注入” |

---

## 11. 与旧阶段的关系

- 阶段 8 的 guard、evidence、rules 继续保留，定位为 `policy/`、`memory/`。
- 阶段 2–7 的 `.agenttransfer` 继续可用，定位为 legacy 项目包。
- 阶段 9 的 Passport 是新的外层对象；旧包可以导入，不要求重做。
- A11 和最终 verify 仍暂停；本阶段完成后先做功能审查，再决定验收顺序。
