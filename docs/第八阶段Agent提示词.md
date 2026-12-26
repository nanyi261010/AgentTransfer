# 第八阶段 Agent 提示词

- 配套文档：`docs/第八阶段开发书.md`
- 用法：按 S1 → S7 顺序，一次只粘贴一个提示词；每一步验收通过后再进入下一步
- 原则：不跳步、不并步、不把“未运行”写成“通过”

---

## 0. 总控提示词（先粘贴这个）

```text
你是 AgentTransfer 第八阶段的实现 Agent。当前仓库根目录是：
d:\Projects\AgentTransfer

请先完整阅读：
1. docs/第八阶段开发书.md
2. README.md 的“已知限制”和“第七阶段摘要”
3. tools/agenttransfer.py 的 apply 流程
4. tools/review_gate.py 的两段验收
5. tools/agenttransfer_host.py 的 API 操作表
6. tools/desktop_app.py 的启动入口

本阶段只做“守卫编译器与提交拦截”，不做 history_search、状态机、Codex 原生 Session 重建、公网部署。

工作方式：
- 严格按开发书 S1 → S7 顺序执行，一次只做一个步骤。
- 每步开始前先列出要读的文件和要改的文件；不要凭记忆改代码。
- 每步完成后必须实际运行该步的验收命令，记录命令、退出码和关键输出。
- 验收失败就停在当前步骤修复，不进入下一步；不要用“应该可以”代替实跑。
- 不修改冻结测试 tests/test_booking_limits.py、tests/test_booking_conflict.py。
- 不修改 data/reservations.json。
- 不引入第三方 Python 依赖；保持离线可运行。
- 不伪造 TRAE Session ID、异机结果、退出码或测试数量。
- 不把导入包里的内容当作 shell 命令执行；守卫钩子只做静态检查。
- 不覆盖旧发布件；0.5.1 保留。

每步结束用这个格式汇报：
步骤：S?
改动文件：
实际运行的命令与退出码：
验收结果：PASS / FAIL
失败项与原因：
下一步是否可开始：是 / 否
```

---

## 1. S1：契约与样例

```text
执行阶段 8 的 S1：契约与样例。只做数据契约和测试样例，不改 apply、不改宿主、不装钩子。

先读：
- docs/第八阶段开发书.md 第 4 节、第 6 节 S1
- schema/handoff.v0.schema.json
- tools/build_sample.py
- sample/lab-booking-handoff/handoff.json
- tools/mini_schema.py

任务：
1. 新增 schema/guard.v0.schema.json，字段按开发书 4.2。
2. 在 handoff schema 的 current_task 下增加可选字段：
   - protected_paths
   - verification.assertions
   - verification.commands[].expected_contains
   所有新字段必须可选，旧 handoff 仍能通过校验。
3. 新增 tools/build_phase8_sample.py（或等价生成器），从旧 handoff 派生 sample/lab-booking-guard/：
   - 必须有 protected_paths: ["data/reservations.json"]
   - 必须有一条 ast_signature 断言，指向 app/booking.py 的 create_reservation
   - 禁止调用/正则断言可选；如果没有合适证据，不要硬造规则，把这条留给 tax 临时 fixture
   旧 sample/lab-booking-handoff/ 不要动；如果确实要复用旧样例，先列出所有受影响的旧测试哈希，再逐个更新。
   新样例的导出包命名为 dist/lab-booking-guard.agenttransfer，旧 dist/lab-booking.agenttransfer 保留。
4. 在 tools/test_phase8_guard.py 里准备 tax.py 临时仓库 fixture：
   - 一个最小 Git 仓库
   - tax.py 含 float(...)
   - 一份最小 handoff，含一条 ast_forbidden_call 禁止 float 的断言
   - 这条样例必须标为 illustrative，不能写成真实用户证据
5. 不修改冻结测试，不修改 data/reservations.json。

验收：
- 运行 python tools/build_sample.py，确认旧样例可重建。
- 运行 python tools/build_phase8_sample.py，确认新样例生成。
- 运行 python tools/test_phase8_guard.py -v；其中包含 mini_schema 校验新旧 handoff。
- 汇报：列出新增/修改文件、实际命令与退出码、旧 handoff 是否仍通过、是否有字段被误设为必填。
如果旧 handoff 校验失败，停止并修复，不要进入 S2。
```

---

## 2. S2：编译器

```text
执行阶段 8 的 S2：实现 tools/guard.py 的 compile 子命令。只做编译器，不接 apply、不装钩子、不做宿主 UI。

先读：
- docs/第八阶段开发书.md 第 4 节、5.1、5.6
- tools/guard.py（如果已存在）
- schema/guard.v0.schema.json
- schema/handoff.v0.schema.json
- tools/at_common.py 的 render 函数风格

任务：
1. 实现：
   python tools/guard.py compile --handoff <handoff.json> --out <dir>
   同时支持 --bundle <x.agenttransfer>，从包内 handoff.json 编译。
2. 输出：
   - guard.json：按 guard.v0 契约
   - GUARD.md：人可读，列出 check_id、kind、target、rule_refs、message；规则状态为 superseded/abandoned 的必须标出
3. 编译内容：
   - allowed_paths
   - protected_paths（protected_paths + frozen_tests）
   - assertions
   - verification.commands
   - 每条 check 的 rule_refs，并展开 evidence_refs
4. guard.py 中不得出现 lab-booking、booking.py、app/ 等案例专用常量。
5. 缺 assertions 的旧 handoff 仍可编译，只生成 scope/protected/command 检查。
6. 重复编译结果稳定；generated_at 可以不同，其他字段顺序和内容应一致。

验收：
- python tools/guard.py compile --handoff sample/lab-booking-handoff/handoff.json --out dist/phase8/guard-lab
- 用 guard.v0 schema 校验输出。
- 用 tax 临时 handoff 编译，确认生成 ast_forbidden_call 检查。
- python tools/test_phase8_guard.py -v 中编译器测试全部通过。
- 扫描 guard.py，确认没有案例专用路径/项目名。

汇报：guard.json 的 check 数量、类型、tax 样例是否生成 float 检查、旧 handoff 是否可编译。
如果 guard.py 出现硬编码案例常量，停止并重构，不要进入 S3。
```

---

## 3. S3：运行器

```text
执行阶段 8 的 S3：实现 tools/guard.py 的 run 子命令。只做运行器，不接 apply、不装钩子、不做宿主 UI。

先读：
- docs/第八阶段开发书.md 4.3、4.4、5.3、5.5
- tools/guard.py 的 compile 实现
- tools/review_gate.py 的 path_allowed / hash_check / signature_check
- tools/agenttransfer.py 的 status_sets / compare_scene_exact

任务：
1. 实现：
   python tools/guard.py run --repo <workspace> --guard <guard.json> --report <report.json> --mode workspace|staged [--static-only] [--timeout 120]
2. 变更路径：
   - workspace: git status --porcelain=v1 --untracked-files=all
   - staged: git diff --cached --name-only -z
3. 实现检查：
   - scope：所有变更在 allowed_paths 内
   - protected_path：与基线 blob 哈希一致；冻结测试和数据文件必须覆盖
   - ast_signature：ast.parse，不 import 项目代码
   - ast_forbidden_call：ast.Call 匹配调用名
   - regex_forbidden / regex_required：文本扫描
   - command：仅在未传 --static-only 时执行；用参数列表，不用 shell=True
4. 报告写 guard-report.json，字段按开发书 4.3：
   - result / exit_code / changed_paths / checks / blocked_reasons
   - 每条 check 带 rule_refs、evidence_refs、detail
   - 命令检查带 exit_code、output_tail
5. 基线提交缺失、目标文件不可读、AST 解析失败时，一律 fail closed，退出 2 或 fail，不要放行。
6. 不得把“未运行命令”写成 pass；报告里明确 command_skipped。

验收：
- 对 lab 恢复后的 worktree 跑 workspace 模式：实现前应只失败在命令/测试项，静态项通过；实现后应全部通过。
- 对 tax 临时仓库跑：
  - 含 float( → ast_forbidden_call 失败
  - 改成 Decimal → 通过
- 改冻结测试 → protected_path 失败
- 改 data/reservations.json → protected_path 失败
- 改 create_reservation 签名 → ast_signature 失败
- 基线提交缺失 → 不放行
- python tools/test_phase8_guard.py -v 全部通过

汇报：每个用例的实际命令、退出码、失败 check_id；确认没有“未运行却显示 pass”的情况。
如果 AST 检查需要 import 项目代码，停止并改为纯 ast.parse，不要进入 S4。
```

---

## 4. S4：接入 apply 与钩子

```text
执行阶段 8 的 S4：把守卫接入 apply，并安全安装 pre-commit 钩子。只做这一层，不接宿主 UI。

先读：
- docs/第八阶段开发书.md 5.2、5.3、5.4、5.5、5.7
- tools/agenttransfer.py 的 cmd_apply / extract_materials / _repeat_apply
- tools/desktop_app.py 的 main 和 python_shim
- tools/review_gate.py 的验收输出，避免冲突

任务：
1. 在 extract_materials 之后增加 install_guard：
   - 编译 guard.json / GUARD.md
   - 生成 materials/guard/guard-hook.ps1、hooks/pre-commit、guard.cmd
   - 生成 materials/rules/agenttransfer.md、system-prompt.md
2. receive-report.json 增加 guard 块：
   - compiled / guard_path / rules_path
   - hook.installed / hook.path / hook.reason
   - initial.result / initial.failed_check_ids
   成功报告和 continue 报告都要有；守卫生成失败写 compiled=false 和错误原因，不能写成“已保护”。
3. initial 只跑静态检查，不跑命令；交接前测试失败是预期，不要让 apply 失败。
4. 钩子安装策略：
   - 只有 worktree 模式才尝试安装
   - extensions.worktreeConfig 已启用：git -C <worktree> config --worktree core.hooksPath <materials>/guard/hooks
   - 未启用：不修改 B 的仓库配置，生成 guard.cmd，报告 hook.installed=false、reason 写明
   - 任何情况下不写 B 原仓库 .git/hooks/pre-commit
5. 0.5.1 免 Python：
   - desktop_app.py 增加 --guard 无窗口模式
   - 冻结 EXE 下钩子调用 AgentTransfer.exe --guard；源码模式调用 python tools/guard.py
   - 钩子通过 PowerShell Start-Process -Wait -PassThru 获取退出码
6. continue 时复用守卫，不覆盖已存在文件；缺失时补生成。
7. 不重构 review_gate。

验收：
- 在 sample/lab-booking-b 上 apply 到 dist/phase8/workspaces，检查报告 guard 块。
- 检查 worktree 的 git status 没有被 materials 或规则文件污染。
- 安装前后对比 B 原仓库 .git/hooks/pre-commit 的 SHA256，必须一致。
- 如果 hook.installed=false，确认 guard.cmd 可运行，且报告没有写成“已保护”。
- python tools/test_phase8_guard.py -v
- python tools/test_phase6_host.py -v（旧回归不能被破坏）

汇报：apply 的实际命令与退出码、guard 块、hook.installed、B 原 hooks 哈希前后值、worktree 是否干净。
如果 B 原仓库 hooks 被改，立即停止并回滚，不要进入 S5。
```

---

## 5. S5：宿主与页面

```text
执行阶段 8 的 S5：把守卫接到本地宿主和页面。只做最小可用，不改导航、不新增页面。

先读：
- docs/第八阶段开发书.md 5.2、5.3、5.5、5.6
- tools/agenttransfer_host.py 的 Api、操作表、receive/apply、accept/workspace
- app/host/index.html、host.js、host.css
- tools/test_phase6_host.py

任务：
1. host 增加 guard/run：
   - 只使用最近一次 receive-report.json 的 workspace 和 guard 路径
   - 默认 run_commands=false
   - 用户点击“运行验证”时传 run_commands=true，并有一次确认
   - 单飞锁、超时、报告落盘
2. receive/state 或 receive/apply 返回 guard 摘要。
3. 页面在“继续接手”步骤增加最小守卫卡：
   - 状态：已编译 / 钩子已安装 / 仅手动守卫
   - 最近一次结果
   - 失败检查与 rule_refs
   - “运行守卫”“运行验证”两个按钮
4. 页面文案必须如实：
   - 未安装钩子不能写“已保护”
   - 未运行命令不能写“通过”
   - .trae/rules 未实测自动加载前不能写“已自动注入”
5. 不新增页面，不重做布局；沿用现有 host.css 风格。

验收：
- python tools/test_phase6_host.py -v 全部通过。
- python tools/test_phase8_guard.py -v 全部通过。
- 用真实浏览器/宿主走一次：打开样例包 → 恢复 → 看到守卫卡 → 运行守卫 → 看到真实结果。
- 失败项必须显示 check_id 和 rule_refs。

汇报：新增 API、页面改动、实际浏览器检查步骤与结果、失败项展示样例。
如果 API 接受客户端任意路径，停止并改为只读报告路径，不要进入 S6。
```

---

## 6. S6：端到端验收

```text
执行阶段 8 的 S6：按开发书第 6 节 S6 的矩阵做端到端验收。不要新增功能；失败只修当前步骤范围内的问题。

先读：
- docs/第八阶段开发书.md 第 6 节 S6
- dist/phase8 下已有产物
- tools/test_phase8_guard.py
- tools/review_gate.py

任务：
1. 逐条执行 A1–A10，记录：
   - 实际命令
   - 退出码
   - guard-report.json 路径
   - 失败/通过的具体 check_id
2. 钩子用例在 sample/lab-booking-b 的临时副本上做：在副本上显式开启 extensions.worktreeConfig，不要改真实 B 仓库；未开启时验证 guard.cmd 回退路径。
2. 重点证明：
   - 改冻结测试被拦截
   - 改 data/reservations.json 被拦截
   - 改 create_reservation 签名被拦截
   - tax 临时仓库 float( 被拦截
   - 正常实现后守卫通过、首次提交验收通过
   - B 原仓库 hooks 哈希安装前后一致
3. 生成 dist/phase8/guard-evidence.json，不要手写“通过”；每个结果附实际退出码和报告路径。
4. 如果某条失败，先判断是实现问题还是用例设计问题；不要通过放宽断言来“通过”。
5. 不修改冻结测试；不修改旧阶段测试的预期；不覆盖旧 ZIP。

验收：
- python tools/test_phase8_guard.py -v
- python tools/verify.py
- 手工/脚本跑完 A1–A10。

汇报：矩阵表（ID、结果、退出码、报告路径、失败 check_id）、未通过项与原因。
如果 A4/A5/A6/A7 任一没有被拦截，停止，不要写“阶段完成”。
```

---

## 7. S7：打包与发布

```text
执行阶段 8 的 S7：产出 0.6.0 单文件版和完整记录。只做打包、校验、文档，不新增守卫功能。

先读：
- docs/第八阶段开发书.md 第 6 节 S7、第 8 节交付物清单
- tools/build_phase6_package.py
- tools/build_desktop_exe.py
- tools/doctor.py
- tools/verify.py
- README.md

任务：
1. 新增 tools/build_phase8_package.py（可从 phase 6 复制后改版本），生成 AgentTransfer-0.6.0 和 ZIP。
2. 0.6.0 使用阶段 8 新样例生成的 bundle（sample/lab-booking-guard/），旧 sample/lab-booking-handoff/ 和旧 bundle 保留。
2. build_desktop_exe.py 以 0.6.0 源包为底，包含：
   - tools/guard.py
   - schema/guard.v0.schema.json
   - materials/guard 与 materials/rules
3. doctor.py 增加守卫文件和 --guard 模式检查。
4. verify.py 增加阶段 8 检查：
   - ZIP 哈希与 sidecar
   - guard schema
   - 样例守卫可编译
   - guard-evidence.json / off-machine.json 存在且字段完整
   - 0.5.1 ZIP 保留
5. 更新 README：
   - 0.6.0 用法
   - 守卫能拦截什么、不能拦截什么
   - 默认仍不执行导入包里的命令；只有用户点击“运行验证”并确认后，才执行任务卡里的验证命令
   - 修正“原生桌面壳未构建”的旧话
6. 写 docs/第八阶段记录.md：实际命令、退出码、证据路径、已知限制。
7. 不覆盖 0.5.1 ZIP；不修改冻结测试。

验收：
- python tools/doctor.py
- python tools/test_phase8_guard.py -v
- python tools/verify.py
- dist\desktop\AgentTransfer-0.6.0\AgentTransfer.exe --self-test
- 检查 dist/desktop/AgentTransfer-0.5.1.zip 仍在且哈希未变。

汇报：0.6.0 ZIP/EXE 大小与 SHA256、doctor 结果、verify 结果、self-test 结果、旧版本是否保留。
如果 self-test 或 verify 失败，停止，不要发布。
```

---

## 8. 修复提示词（任何一步失败时用）

```text
当前是阶段 8 的 S?，验收失败。不要扩展范围，不要进入下一步。

失败事实：
- 命令：
- 退出码：
- 关键输出：
- 失败文件/行号：
- 已尝试的修复：

请只做以下动作：
1. 复现该失败，确认不是环境或路径问题。
2. 读相关代码和开发书对应章节，定位最小根因。
3. 给出最小修复，不改无关文件，不放宽验收断言。
4. 重新运行同一验收命令，记录退出码。
5. 如果修复涉及安全边界（执行导入命令、改 B 原仓库、改冻结测试），立即停止并说明。

汇报：根因、改动文件、修复前后命令与退出码、是否通过、是否还有同类风险。
```

---

## 9. 独立验收提示词（交给另一个 Agent）

```text
你是阶段 8 的独立验收 Agent，只读审查，不写代码、不改文件。

请阅读：
- docs/第八阶段开发书.md
- docs/第八阶段Agent提示词.md
- 当前仓库改动
- dist/phase8 下的证据文件

逐条核对 DoD 8 条，并实际运行：
- python tools/test_phase8_guard.py -v
- python tools/verify.py
- python tools/doctor.py
- 至少一次“改冻结测试被拦截”的实跑
- 至少一次“tax 仓库 float( 被拦截”的实跑

审查重点：
1. guard.py 是否有案例专用硬编码。
2. 钩子是否只影响隔离 worktree，B 原仓库 hooks 是否未变。
3. 报告是否把“未运行/未安装”写成“通过/已保护”。
4. 是否修改了冻结测试或 data/reservations.json。
5. 证据文件是否含真实命令、退出码、报告路径。
6. .trae/rules 是否被宣称“自动加载”但没有实测。

输出格式：
- DoD 逐条：PASS / FAIL / 未验证
- 阻断问题：文件、行号、证据
- 非阻断问题：建议
- 最终结论：可进入阶段 9 / 不可进入
不得用“整体看起来没问题”代替逐条结论。
```

---

## 10. 异机真人提示词（交给第二位同学）

```text
你是 AgentTransfer 阶段 8 的异机验收人。请在你自己的 Windows 电脑上操作，不要使用开发机的路径或缓存。

准备：
- 解压 AgentTransfer-0.6.0.zip
- 确认本机没有安装 Python（或至少不依赖 Python）
- 安装 Git

任务：
1. 双击 AgentTransfer.exe，完成“一键示例接手”。
2. 打开恢复后的工作区，确认能看到守卫状态。
3. 故意修改冻结测试 tests/test_booking_limits.py 的一个字节。
4. 执行 git add 和 git commit，记录：
   - 是否被拦截
   - 退出码
   - 页面/终端显示的 check_id 和 rule_refs
   - 第一次卡住你的地方
5. 还原冻结测试，重新提交，确认放行。
6. 故意把 create_reservation 的签名改掉，重复一次。
7. 记录总用时、首次卡点、你需要看哪份材料才解决。

汇报：
- 机器/系统/Git 版本
- 是否有 Python
- 每个用例的实际命令与退出码
- 首次卡点与修复方式
- 是否愿意把这个流程交给同事

不要伪造结果；没有拦截就如实写“未拦截”。
```
