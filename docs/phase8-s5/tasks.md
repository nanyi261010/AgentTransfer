# S5 任务清单

状态：待批准
Spec：`docs/phase8-s5/spec.md`

- [ ] T1 `tools/agenttransfer_host.py`：新增 `Api._guard_context`，只从 `state.report` 读取 workspace、materials、guard，并校验 `materials.name=="materials"`、`guard_path == materials/guard/guard.json`；worktree 模式下 workspace 必须等于 `report.worktree.path`。
- [ ] T2 `tools/agenttransfer_host.py`：新增 `_guard_latest`，逐个校验候选报告的路径归属、`handoff_id`、`guard_version`、字段类型；无效报告记入 `ignored` 并回退；两个候选都无效时 `compiled=true` 返回 `latest.result=error`；报告带非空 `error` 时也返回 `error`。
- [ ] T3 `tools/agenttransfer_host.py`：新增 `_guard_summary`，best-effort；读取前做归属校验，任何读取/解析异常只落到 `latest.error`，不向 `receive/apply`、`receive/continue`、`receive/state` 抛错。
- [ ] T4 `tools/agenttransfer_host.py`：新增 `Api.guard_run`，只接受 `run_commands`、`confirm`；非 dict 请求体 `bad_request`；默认静态；`run_commands=true` 必须 `confirm=true`，且该分支在删报告、拿锁、起进程之前返回；`run_commands=true` 且 `command_check_count==0` 返回 `no_command_checks`。
- [ ] T5 `tools/agenttransfer_host.py`：源码模式用 `str((TOOLS / "guard.py").resolve())` + `cwd=TOOLS`；仅冻结模式用 `sys.executable --guard`；单飞锁；超时；删除旧 `host-report.json` 后运行并落盘；`run_backend` 前创建 `guard-*.log` 并写入 command。
- [ ] T6 `tools/agenttransfer_host.py`：`Handler._handle_api` 对 `guard/run` 保留原始请求体类型并拒绝非 dict；路由表增加 `guard/run`；`receive_apply`、`receive_continue`、`receive_state`、`demo_start` 返回 `guard` 摘要。
- [ ] T7 `app/host/index.html`：在 `#continue-body` 内、接手指令卡前增加 `#guard-card`，包含状态 pill、facts、note、失败容器、`运行守卫`、`运行验证`。
- [ ] T8 `app/host/host.js`：增加 `S.guard`；在 `runApply`、`runContinue`、`restoreSession`、`runDemo` 接收摘要；清空 `S.report` 时同时清空 `S.guard`；实现 `renderGuard`、`runGuard`；绑定两个按钮；`renderContinue` 末尾调用 `renderGuard`。
- [ ] T9 `app/host/host.js`：`renderGuard` 按 `latest.result × commands_ran` 输出文案：`fail` 不得写“静态检查通过”；未运行命令不得写“通过”；补 `error`/`not_run`；`command_checks>0 && commands_ran=false` 时明确写“命令检查未运行；静态检查未发现问题不代表测试通过”；所有字段用 `esc()`。
- [ ] T10 `app/host/host.css`：新增守卫失败项样式，沿用现有卡片、pill、hint 变量。
- [ ] T11 文案核对：未装钩子不写“已保护”；未跑命令不写“通过”；`.trae/rules` 只写“自动加载未实测”。
- [ ] T12 `tools/test_phase6_host.py`：新增守卫回归，覆盖摘要、静态运行、路径注入 `bad_request`、非 dict `bad_request`。
- [ ] T13 `tools/test_phase6_host.py`：`confirm_required` 用例断言 `host-report.json` 未生成/哨兵未变、`runtime/logs/guard-*.log` 未出现、`health.busy=false`。
- [ ] T14 `tools/test_phase6_host.py`：旧报告回退用例：错误 `handoff_id`/`guard_version` 被忽略并回退到 `initial`；有效 `hook-report.json` 成为 `latest.source=hook`；全部报告不可用时 `receive/state` 仍成功且 `guard.latest.result=error`。
- [ ] T15 `tools/test_phase6_host.py`：改动受保护文件后静态守卫 `fail`，失败项包含 `check_id` 与 `rule_refs`。
- [ ] T16 运行 `python tools/test_phase6_host.py -v`，记录退出码与测试数。
- [ ] T17 运行 `python tools/test_phase8_guard.py -v`，记录退出码与测试数。
- [ ] T18 真实浏览器/宿主：临时克隆 B → 打开 guard 样例包 → 恢复 → 进入“继续接手” → 看到守卫卡 → 改动受保护文件 → 点击“运行守卫” → 记录真实失败项与 `rule_refs`。
- [ ] T19 真实宿主 API：验证“运行验证”不带 `confirm` 返回 `confirm_required` 且无副作用，带 `confirm=true` 真实执行并生成报告。
- [ ] T20 汇报新增 API、页面改动、浏览器步骤与结果、失败项展示样例；确认未进入 S6。
