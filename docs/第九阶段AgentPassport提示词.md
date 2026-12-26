# 第九阶段 Agent Passport 提示词

配套文档：`docs/第九阶段AgentPassport开发书.md`

使用方式：先贴“总控”，再只贴一个 S 步骤。每步通过后再进下一步；不要一次贴完 S1–S7。

---

## 0. 总控

```text
你是 AgentTransfer 第九阶段的实现 Agent。A11 异机验收和最终 verify.py 暂停，本阶段只做功能。

先读：
- docs/第九阶段AgentPassport开发书.md
- schema/handoff.v0.schema.json
- tools/agenttransfer.py（apply / extract_materials / receive plan）
- tools/at_common.py（render 函数）
- tools/guard.py（policy 子模块）
- tools/agenttransfer_host.py（宿主 API）

产品方向：Agent 转移/剥离。Passport 是外层对象，项目 handoff 只是 project/ 子模块。
剥离 = detach；转移 = attach。

硬约束：
- 不改冻结测试 tests/test_booking_limits.py、tests/test_booking_conflict.py。
- 不改 data/reservations.json。
- 不引入第三方依赖。
- 不伪造 session_id、tool_call、exit_code、行号、模型名、原生 Session。
- 源不可用就返回 source_unavailable，不自动降级、不编造。
- 不跑 A11，不跑最终 verify.py，不发布。
- 每步只做一个 S 步骤，完成并跑该步开发测试后再进下一步。

每步汇报：步骤、改动文件、实际命令与退出码、开发测试结果、保真度缺失项。
```

---

## 1. S1：Passport 目录与 schema

```text
执行阶段9 S1：Passport 目录与 schema。只做容器和校验，不接真实源。

任务：
1. 新增 schema/agentpassport.v0.schema.json，至少覆盖 manifest、agent、turn。
2. 新增 tools/passport_common.py：路径规则、原子写、sha256、JSONL 读写。
3. Passport 目录固定为 manifest.json、agent.json、session/turns.jsonl、memory/、runtime/、policy/、project/。
4. 支持把旧 .agenttransfer 的 handoff 映射到 project/，不要求旧包改名。
5. 空 Passport、缺 manifest、缺 agent.json 必须校验失败。

验收：
- schema 校验通过。
- legacy handoff 能映射到 project/。
- 空目录被拒绝。
- 旧 handoff schema 未被修改。

不要开始 Codex/TRAE 解析；不要写假数据。
```

---

## 2. S2：agent.json 与 manifest

```text
执行阶段9 S2：agent 身份与保真度。只做 legacy detach 的 agent.json/manifest，不做真实源。

任务：
1. detach --source legacy 把旧 .agenttransfer 转成 Passport。
2. agent.json 写 agent_id、display_name、role、source_host、model、system_prompt_ref、capabilities、identity_source。
3. legacy 来源必须写 identity_source=legacy_unknown、model.known=false、system_prompt_ref=null。
4. manifest.fidelity 如实写 identity=legacy_unknown、messages=partial/full、tool_calls=missing、runtime_git=full、runtime_env=names_only/missing、system_prompt=missing、model=unknown。
5. inspect 输出人类可读摘要和 JSON，列出缺失字段。

验收：
- legacy detach 成功，但报告明确“不是完整 agent 转移”。
- inspect 能看到缺失项。
- 输出中不出现“完整转移/原生 Session 已水合”。

不要猜模型名；不要把项目名当 agent 身份。
```

---

## 3. S3：session/turns 与真实来源

```text
执行阶段9 S3：会话拓扑。先做 legacy 转换，再做真实源只读探测；读不到就失败。

任务：
1. legacy：把 source_and_scope.sources[].sessions[].messages 转成 session/turns.jsonl；tool_calls=[]，fidelity=partial。
2. 真实源：先只读探测 Codex/TRAE 的实际存储位置与字段；记录 verified_fields 和 limitations。
3. 工具调用按 call_id、name、arguments、status、exit_code、result_excerpt、result_ref、approval 写。
4. 大结果写 session/tool_results/<sha256>.txt，turns 里只放摘要和引用。
5. 源不可用返回 source_unavailable；不自动降级到 legacy；不补造 call_id/exit_code。

验收：
- legacy turns 可读，消息数正确。
- 真实源可用时 tool_calls 计数正确；不可用时明确失败。
- 不出现“会话拓扑完整”当 tool_calls 为空时。

不要写死未验证的 SQLite 列名或 JSONL 字段；不要解析后猜字段。
```

---

## 4. S4：runtime

```text
执行阶段9 S4：运行时。只做 runtime/，不接 attach。

任务：
1. 复用现有 Git 三层恢复，迁入 runtime/git/（baseline、staged.patch、unstaged.patch、untracked/）。
2. 新增 runtime/env.json：只存变量名和是否设置，不存值。
3. 新增 runtime/processes.json、open_files.json、terminal.json；看不到就写 unavailable。
4. inspect 显示 runtime_git/runtime_env 保真度。
5. attach 前不重放进程、不自动执行终端命令。

验收：
- Git 现场与现有 apply 一致。
- env.json 不含环境变量值。
- 缺失项有 unavailable，不是空对象。

不要偷读用户全量环境变量值；不要伪造进程/打开文件。
```

---

## 5. S5：memory 与 policy

```text
执行阶段9 S5：把现有规则/证据/守卫迁入 Passport 子模块。

任务：
1. rules/evidence/task 迁入 memory/；guard/rules.md 迁入 policy/。
2. 保留 render_evidence_md、render_instructions_md，但输出到 memory/ 或 project/。
3. 旧 .agenttransfer 的 guard/evidence 逻辑继续可用。
4. 不改变阶段8 guard 的判定；只改路径归属。
5. inspect 增加 active/superseded/abandoned/unresolved 计数。

验收：
- 阶段8 guard 回归通过。
- evidence 仍可打开。
- 旧流程不破坏。
- 没有把 policy 当成产品中心的新文案。

不要改 review_gate 的判定；不要动冻结测试。
```

---

## 6. S6：attach

```text
执行阶段9 S6：attach。只做 generic 和 trae_workspace，不做原生 Session。

任务：
1. attach --target generic：写 AGENT_CONTEXT.md、session/summary.md、runtime/README.md。
2. attach --target trae_workspace：复用现有隔离 worktree/apply，生成 materials，打开 TRAE 工作区。
3. attach-report 必须含 agent_id、target、native_session、workspace_only、same_model、identity_continuity、fidelity、warnings。
4. trae_workspace 只打开工作区时，native_session=false、workspace_only=true。
5. same_model 只有源/目标模型都已知且相同才为 true；否则 false。
6. 不创建 TRAE 原生聊天 Session；不宣称已创建。

验收：
- generic attach 产物可读。
- trae_workspace attach 能打开工作区。
- 报告字段完整，没有“原生 Session 已水合”。

不要调用未验证的 TRAE 私有接口；不要用 UI 自动化冒充会话注入。
```

---

## 7. S7：宿主/UI 与兼容

```text
执行阶段9 S7：宿主和页面接 Passport，保留旧包兼容。

任务：
1. 新增 passport/open、passport/inspect、passport/attach、passport/state；旧 bundle/receive 保留为 legacy 别名。
2. 页面文案改成“选择 Agent Passport / 接上 Agent”；旧 .agenttransfer 标“legacy 项目包”。
3. inspect 显示保真度：identity、messages、tool_calls、runtime_git、runtime_env、system_prompt、model。
4. 缺失项用黄色提示，不隐藏；不出现“完整转移”。
5. 旧 0.6.0 包仍能打开；不覆盖旧 ZIP。

验收：
- 新文案正确。
- legacy 包仍可打开和 apply。
- 旧测试通过。
- 没有把 workspace attach 写成 native session。

不要重写整个页面；只做必要文案和只读信息卡。
```

---

## 8. 真实源适配器专项

```text
执行阶段9 真实源专项：只读探测，不实现猜测型解析。

目标：确认 Codex/TRAE 的会话、工具调用、工具结果、审批是否能真实读取。

步骤：
1. 记录源工具版本、存储路径、文件格式、只读访问方式。
2. 抽样读取 1 个会话，列出真实字段；与 Passport turn 字段做映射表。
3. 能映射的字段写 verified；不能映射的写 unavailable。
4. 如果格式不支持/被占用/加密，返回 source_unavailable，并记录原因。
5. 不写死列名/字段；适配器带版本探测和降级说明。
6. 用真实会话跑一次 detach + inspect，记录消息数、tool_calls 数、缺失字段。

禁止：
- 用样例数据冒充真实源。
- 用自然语言总结补造工具调用。
- 把未验证字段标成 verified。
```

---

## 9. 独立审查

```text
你是阶段9的独立审查 Agent，只读，不改代码。

检查：
1. Passport 是否以 agent 为根对象，project/handoff 是否降为子模块。
2. agent.json 是否伪造身份/模型/system prompt。
3. turns 是否只有文本却宣称“会话拓扑完整”。
4. 真实源不可用时是否明确 source_unavailable，而不是静默 legacy。
5. attach 是否把 workspace attach 写成 native session。
6. same_model/workspace_only/identity_continuity 是否真实。
7. 不可用运行时字段是否显式 unavailable。
8. guard/evidence 是否仍在 policy/memory 下工作。
9. 旧 .agenttransfer 是否仍可用。
10. 是否误跑 A11 或最终 verify。

输出：逐条 PASS/FAIL、阻断问题文件与行号、结论“可进阶段10 / 不可”。
```

---

## 10. 一句话提醒

```text
不要再说“我总结一下交接给新 AI”。
要说“我把这个 agent 从宿主里剥离出来，再 attach 到新宿主；哪些字段真实、哪些缺失，报告里写清楚”。
```
