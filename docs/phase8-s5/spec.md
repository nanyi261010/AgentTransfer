# 第八阶段 S5：守卫接入本地宿主与页面

状态：待批准后实施
来源：`docs/第八阶段开发书.md` 5.2、5.3、5.5、5.6、S5
范围：只接宿主 API 和“继续接手”页的最小守卫卡；不改导航、不新增页面、不改 S6 范围。

## 1. 现状结论

- `tools/agenttransfer.py` 的 `install_guard` 已把守卫材料写到
  `<workspace>/materials/guard/`，并在 `receive-report.json` 写入 `guard` 块：
  `compiled`、`guard_path`、`rules_path`、`system_prompt_path`、`hook.installed`、
  `hook.path`、`hook.reason`、`hook.guard_cmd`、`initial.result`、
  `initial.failed_check_ids`、`initial.report_path`、`initial.command_checks_skipped`。
- `tools/agenttransfer_host.py` 已有固定操作表和 `HostState.job_lock` 单飞锁；
  `receive/apply` 成功后把完整报告存入 `state.report`，`receive/state` 目前只返回
  `report`、`report_path`、`workspace`。
- `app/host/index.html` 的“继续接手”面板已有 `#continue-body`、`#continue-facts`、
  `#continue-paths` 和 `#progress-facts`，可以在现有网格后插入守卫卡。
- `app/host/host.js` 的 `renderContinue` 负责渲染该面板；`S` 当前没有守卫状态。
- `tools/guard.py run` 已支持 `--static-only`，静态模式下命令检查结果为 `skipped`，
  并写 `command_checks_skipped`，不会把未运行命令写成 `pass`。

## 2. 安全不变量（硬停止条件）

1. `guard/run` 不接受客户端提供的 workspace、guard、report、repo 或任意路径。
   请求体只允许 `run_commands` 和 `confirm` 两个键；出现其他键直接返回
   `bad_request`，不忽略、不落盘、不执行。
2. 路径只从最近一次 `state.report` 读取：
   - workspace：`report.next.open_directory`
   - guard：`report.guard.guard_path`
   - materials：`report.materials.path`
   并且 `guard_path.resolve()` 必须等于
   `(materials / "guard" / "guard.json").resolve()`，否则拒绝。
3. 默认 `run_commands=false`。只有 `run_commands=true` 且 `confirm=true` 才允许执行
   命令检查；缺少 `confirm` 返回 `confirm_required`，不获取单飞锁、不启动进程。
4. 命令仍由 `guard.py` 用参数列表执行，不使用 shell；宿主只调用固定的
   `guard.py run`，不执行 handoff 里的任意字符串。
5. 未安装钩子时页面不得出现“已保护”；命令未运行时不得出现“通过”；
   `.trae/rules` 自动加载未实测时不得出现“已自动注入”。
6. 非 dict 请求体（数组、字符串、`null`）返回 `bad_request`，不进入路径读取、
   锁获取或进程启动。
7. 守卫摘要必须是 best-effort：报告损坏、缺失、`handoff_id` 或 `guard_version`
   不匹配时，`latest.result=error`，但 `receive/apply`、`receive/continue`、
   `receive/state` 的主结果仍正常返回。

## 3. API 设计

### 3.1 `POST /api/guard/run`

请求体：

```json
{
  "run_commands": false,
  "confirm": false
}
```

- 两个字段都必须是布尔值；缺省视为 `false`。
- 任何额外键（尤其 `workspace`、`guard`、`guard_path`、`report`、`repo`、`target`）
  返回 400 语义的 `HostError("bad_request", ...)`。
- 非 dict 请求体返回 `HostError("bad_request", ...)`。`Handler._handle_api` 目前把
  非 dict 统一替换成 `{}`，S5 需要在分发 `guard/run` 时保留原始类型并拒绝，
  不能静默变成空对象。
- `run_commands=true` 且 `confirm!=true`：`HostError("confirm_required", ...)`。
  该错误必须在删除旧报告、获取 `job_lock`、启动 `guard.py` 之前返回；
  回归测试要断言 `host-report.json` 未生成/未变化，且 `runtime/logs/guard-*.log`
  未出现。

实现位置：`tools/agenttransfer_host.py` 的 `Api` 类，新增：

- `_guard_context(report)`：只做第 2 节的路径读取和归属校验；还必须校验
  `materials.name=="materials"`、`guard_path == materials/guard/guard.json`；
  如果 `report.worktree.path` 非空，则工作区必须等于该隔离工作区路径。
  不要求 materials 位于工作区内部：worktree 模式下二者是交接目录下的兄弟目录。
- `_guard_summary(report)`：给页面和 `receive/*` 复用的摘要。
- `_guard_latest(report, guard_block)`：读取最近一次有效守卫报告。
- `guard_run(body)`：单飞、超时、报告落盘。

`guard_run` 的执行顺序（不可交换）：

1. 校验 body 是 dict、只有 `run_commands`/`confirm`、两个值都是 bool。
2. `run_commands=true` 且 `confirm!=true` → `confirm_required`。
3. 读取 `state.report` 并执行 `_guard_context`；路径不合法 → 对应错误。
4. `run_commands=true` 且 `command_check_count==0` → `no_command_checks`，
   不进入第 5 步。
5. `state.acquire_job()`；删除旧 `host-report.json`；创建 `guard-*.log`；
   启动 `guard.py`。
6. `finally` 释放 `job_lock`。

第 2、3、4 步都不得写 `host-report.json`、不得创建 `guard-*.log`、不得启动
`guard.py`。

固定执行：

- 源码模式：`[sys.executable, str((TOOLS / "guard.py").resolve()), "run",
  "--repo", <workspace>, "--guard", <guard.json>,
  "--report", <materials>/guard/host-report.json, "--mode", "workspace",
  "--static-only", "--timeout", "120"]`，`cwd=TOOLS`。
- 冻结模式：`[sys.executable, "--guard", "run", ...]`，其余参数相同，`cwd=TOOLS`。
  只有 `getattr(sys, "frozen", False)` 为真时才使用 `--guard`，源码模式不得走
  `sys.executable --guard`。
- `run_commands=true` 时去掉 `--static-only`。
- 宿主进程超时：静态 180 秒；含命令时 `min(900, max(180, 60 + 120 * 命令检查数))`。
- 运行前删除旧的 `host-report.json`，避免超时后读到旧结果；运行后用
  `guard.py` 写出的真实报告作为唯一结果来源。
- 日志写到 `runtime/logs/guard-<stamp>.log`，在 `run_backend` 之前创建并写入
  command；`confirm_required` 分支在此之前返回，因此“没有 guard 日志”可作为
  “没有进入启动路径”的可核对证据。
- 单飞：进入后端调用前 `state.acquire_job()`，`finally` 释放；并发请求返回
  `busy`。

响应：

```json
{
  "status": "pass|fail|error|timeout",
  "run_commands": false,
  "mode": "workspace",
  "exit_code": 0,
  "timeout": false,
  "elapsed_ms": 123,
  "report": {},
  "report_path": "<materials>/guard/host-report.json",
  "guard": {},
  "output_tail": "...",
  "log_path": "..."
}
```

`status` 规则：

- 宿主超时：`timeout`，`report=null`，不伪造守卫结果。
- 没有报告或 `guard.py` 工具错误（退出码 2）：`error`。
- 否则取报告里的 `pass|fail`。

### 3.2 守卫摘要（`receive/apply`、`receive/continue`、`receive/state`）

三个接口都在顶层增加 `"guard"` 字段。摘要结构：

```json
{
  "compiled": true,
  "status": "hook_installed|manual_only|not_compiled",
  "guard_path": "...",
  "rules_path": "...",
  "system_prompt_path": "...",
  "hook": {"installed": false, "path": null, "reason": "...", "guard_cmd": "..."},
  "initial": {"result": "pass", "failed_check_ids": [], "report_path": "..."},
  "command_check_count": 3,
  "rules_auto_loaded": false,
  "latest": {
    "source": "initial|host_run|hook|null",
    "result": "pass|fail|error|not_run",
    "mode": "workspace",
    "commands_run_by": "hook_skipped|user",
    "commands_ran": false,
    "command_checks": 3,
    "command_checks_skipped": 3,
    "generated_at": "...",
    "report_path": "...",
    "ignored": [],
    "error": "",
    "failed_checks": [
      {
        "check_id": "G-004",
        "kind": "protected_path",
        "target": "data/reservations.json",
        "detail": "...",
        "rule_refs": ["R-002"],
        "evidence_refs": ["E-003"]
      }
    ],
    "skipped_checks": [],
    "blocked_reasons": []
  }
}
```

最近报告选择（`_guard_latest` 必须逐项校验，不能只按 mtime 取值）：

1. 候选 `initial`：`report.guard.initial.report_path`，解析后必须等于
   `<materials>/guard/initial-report.json`。
2. 候选 `host_run`：`<materials>/guard/host-report.json`。
3. 候选 `hook`：`<materials>/guard/hook-report.json`（提交钩子写的静态报告）。
4. 三个候选都必须满足：
   - 路径解析后位于 `<materials>/guard/` 的直接子文件，后缀 `.json`；
   - JSON 是 dict；
   - `handoff_id` 等于 `report.handoff_id`；
   - `guard_version` 等于 `guard.json` 里的 `guard_version`；
   - `mode`、`checks`、`result` 字段类型可用。
5. 任一校验失败就忽略该候选并记录 `ignored: [{path, reason}]`，回退到其他
   有效候选；不把旧报告伪装成最新结果。
6. 多个有效候选时，按 `generated_at`（相同时按文件 mtime）选最新；仍相同
   时优先 `hook`，其次 `host_run`，最后 `initial`。
7. 全部候选都无效或不存在：
   - `compiled=false`：`latest.result="not_run"`；
   - `compiled=true`：`latest.result="error"`，`latest.error` 写明报告缺失/
     损坏/不匹配，`failed_checks=[]`，不编造 `check_id`、`rule_refs` 或 `pass`。
8. 有效报告里的失败项保留 `check_id`、`kind`、`target`、`detail`、`rule_refs`、
   `evidence_refs`；`commands_ran` 只在命令检查 `result` 为 `pass|fail` 且
   `command_skipped` 不为真时为 `true`。
9. 报告带非空 `error` 字段（例如 `guard.py` 工具错误报告）时，
   `latest.result="error"`，不能显示成普通“未通过”。

`_guard_summary` 必须 best-effort：

- 内部所有文件读取、JSON 解析、路径解析都各自捕获异常；任何异常只影响
  `latest`/`error` 字段，不向 `receive/apply`、`receive/continue`、`receive/state`
  抛错。
- 读取 `guard.json` 和报告前，必须先做与 `_guard_context` 相同的归属校验；
  校验失败时不得读取该路径，只把原因写进 `latest.ignored`/`latest.error`。
- `guard.json` 损坏时 `command_check_count=0`、`latest.result="error"`，
  但 `compiled` 仍按 `report.guard.compiled` 原样返回。
- `latest` 字段始终存在，至少包含 `result`、`failed_checks`、`error`。

`demo/start` 走的是 `receive_apply`/`receive_continue`，也要在顶层返回
`guard` 摘要；`host.js` 的 `runDemo` 读取它并设置 `S.guard`。旧样例包没有
`guard` 块时返回 `compiled=false`，页面显示“未编译”，不得误判为已保护。

`status` 规则：

- `compiled=false` → `not_compiled`
- `compiled=true` 且 `hook.installed=true` → `hook_installed`
- 其余 → `manual_only`

## 4. 页面设计

### 4.1 DOM（`app/host/index.html`）

在“继续接手”面板 `#continue-body` 内、接手指令卡之前插入一张现有 `.card`：

- `#guard-card`
- `#guard-state`（pill）
- `#guard-facts`（`.kv-grid`）
- `#guard-note`（`.note`）
- `#guard-failures`（失败检查容器）
- `#btn-guard-run`： “运行守卫”
- `#btn-guard-verify`： “运行验证”
- `#guard-hint`：一行操作说明

不新增导航按钮、不新增面板、不改 `STEP_ORDER`。

### 4.2 渲染（`app/host/host.js`）

- `S` 增加 `guard: null`。
- `runApply`、`runContinue`、`restoreSession`、`runDemo` 分别接收响应里的
  `guard` 并赋值；`runDemo` 可回退读取 `data.apply.guard`。
- 所有清空 `S.report` 的路径（重新打开包、重新预检、切换仓库）同时清空
  `S.guard`，避免旧守卫卡跟新报告混用。
- `renderContinue` 末尾调用 `renderGuard()`。
- `renderGuard()`：
  - 状态 pill：`未编译`（bad）/`钩子已安装`（ok）/`仅手动守卫`（warn）。
  - facts：守卫编译、提交钩子、规则材料、最近结果、结果来源、命令检查、
    报告时间。
  - 结果来源按 `latest.source` 显示：`initial`→“恢复初检”，`host_run`→
    “手动运行”，`hook`→“提交钩子”，`null`→“无”。
  - `#guard-note` 根据实际情况拼接，不写绝对结论。
  - 失败检查逐条显示 `check_id`、`kind`、`target`、`detail`、`rule_refs`；
    没有 `rule_refs` 时显示“（无）”，不省略。
  - 所有来自后端/报告的字符串都用现有 `esc()` 转义，不拼未转义 HTML。
  - `btn-guard-run.disabled = !compiled`。
  - `btn-guard-verify.disabled = !compiled || command_check_count === 0`。
- `runGuard(runCommands)`：
  - `runCommands=false` 直接调用 `guard/run`，`confirm=false`。
  - `runCommands=true` 先调用 `dialog/confirm`，文案说明“会执行 handoff 中的命令”，
    用户确认后才调用 `guard/run`，并传 `confirm=true`。
  - 使用 `withBusy`；成功后用响应里的 `guard` 重绘，并 toast 真实状态。
  - 失败/超时显示错误信息，不把旧结果当新结果。
- `bind()` 注册两个按钮。

### 4.3 文案矩阵（必须如实）

结果文案按 `latest.result × latest.commands_ran` 展开，不能用“静态检查通过”
覆盖失败、出错或未运行：

| `latest.result` | `commands_ran` | 状态文案 | 附加要求 |
| --- | --- | --- | --- |
| `pass` | `true` | “守卫通过（命令已运行）” | 只能指守卫通过，不写“测试通过” |
| `pass` | `false` 且 `command_checks>0` | “静态检查未发现问题（命令未运行）” | note 必须写“命令检查未运行；静态检查未发现问题不代表测试通过” |
| `pass` | `false` 且 `command_checks=0` | “静态检查未发现问题（无命令检查）” | 不暗示跑过测试 |
| `fail` | `true` | “未通过（命令已运行）” | 必须列出失败项 |
| `fail` | `false` | “未通过（静态检查）” | 必须列出失败项；禁止显示“静态检查通过” |
| `error` | 任意 | “运行出错”或“报告不可用” | 禁止“通过”“静态检查通过” |
| `not_run` | 任意 | “未运行” | 禁止“通过”“静态检查通过” |

其他文案规则：

| 条件 | 允许文案 | 禁止文案 |
| --- | --- | --- |
| `hook.installed=false` | “钩子未安装，仅手动守卫” | “已保护”“自动拦截” |
| `.trae/rules` 未实测 | “规则材料已生成；自动加载未实测” | “已自动注入” |
| `compiled=false` | “守卫未编译” | “已编译” |
| `latest.result=fail` | “未通过” + 失败项 | “通过”“静态检查通过” |
| `latest.result=error` | “运行出错”“报告不可用” | “未通过”“静态检查通过” |
| `latest.result=not_run` | “未运行” | “通过”“未通过” |

### 4.4 样式（`app/host/host.css`）

只新增守卫卡需要的少量类，沿用现有卡片、pill、hint 风格：

- `.guard-failures`
- `.guard-failure`
- `.guard-failure-head`
- 失败项使用现有 `--bad-soft`、`#fecaca`，不重做布局。

## 5. 文件级改动

| 文件 | 改动 |
| --- | --- |
| `tools/agenttransfer_host.py` | `Api` 新增 `_guard_context`、`_guard_latest`、`_guard_summary`、`guard_run`；`Handler._handle_api` 对 `guard/run` 的非 dict 请求体返回 `bad_request`；路由表增加 `guard/run`；`receive_apply`、`receive_continue`、`receive_state`、`demo_start` 返回 `guard` |
| `app/host/index.html` | `#continue-body` 内新增守卫卡 |
| `app/host/host.js` | `S.guard`、`renderGuard`、`runGuard`、按钮绑定、`runApply`/`runContinue`/`restoreSession`/`runDemo` 响应赋值、清空报告时清空守卫 |
| `app/host/host.css` | 守卫失败项样式 |
| `tools/test_phase6_host.py` | 新增守卫 API 回归：摘要、静态运行、`confirm_required` 无副作用、路径注入/非 dict 拒绝、旧报告回退、best-effort 摘要、失败项含 `check_id` 与 `rule_refs` |

## 6. 测试与验收

必须实际运行并记录退出码：

```powershell
python tools/test_phase6_host.py -v
python tools/test_phase8_guard.py -v
```

新增回归要点：

1. `receive/apply` 返回的 `guard.compiled=true`，`status` 为
   `manual_only` 或 `hook_installed`。
2. `guard/run {run_commands:false}` 返回 `ok=true`，报告写到
   `<materials>/guard/host-report.json`，`latest.commands_run_by=hook_skipped`。
3. `guard/run {run_commands:true}` 不带 `confirm` 返回 `confirm_required`，
   并断言：
   - `host-report.json` 未生成；或预先放入的哨兵文件内容与 mtime 未变；
   - `runtime/logs/guard-*.log` 未出现；
   - 请求返回后 `health.busy=false`，没有进程被启动。
4. `guard/run {run_commands:false, guard_path:"<任意路径>"}` 返回 `bad_request`，
   不执行、不读取该路径。
5. 非 dict 请求体（JSON 数组/字符串）调用 `guard/run` 返回 `bad_request`，
   不进入路径读取、锁或进程启动。
6. `_guard_latest` 校验：
   - 把 `host-report.json` 换成 `handoff_id` 错误或 `guard_version` 不匹配的报告；
   - `receive/state` 仍成功，`guard.latest` 回退到 `initial`，`ignored` 记录原因；
   - 放入有效的 `hook-report.json`，`guard.latest.source=="hook"`；
   - 再把 `initial-report.json` 和 `hook-report.json` 也破坏/移走，`receive/state`
     仍成功，`guard.latest.result=error`，主 `report` 字段不变。
7. 在临时工作区改动受保护文件后运行静态守卫，结果 `fail`，失败项包含
   `check_id` 和 `rule_refs`，且页面文案不会出现“静态检查通过”。
8. `test_phase8_guard.py` 原有 21 项不回归。

## 7. 真实浏览器/宿主检查步骤

1. 用临时目录克隆 `sample/lab-booking-b`，不碰原仓库。
2. 启动 `python tools/agenttransfer_host.py --no-browser --port <port> --runtime <temp>`。
3. 通过宿主固定 API 打开 `dist/lab-booking-guard.agenttransfer`，对临时克隆执行
   `receive/plan` + `receive/apply`，得到真实 `receive-report.json`。
4. 在临时工作区改动受保护文件，制造真实失败。
5. 浏览器打开宿主页面，进入“继续接手”，确认守卫卡可见且显示“仅手动守卫/钩子未安装”。
6. 点击“运行守卫”，确认出现真实失败项，页面显示 `check_id` 与 `rule_refs`。
7. 记录端口、工作区、报告路径、失败项样例。
8. “运行验证”的确认链路通过宿主 API 验证：
   - 不带 `confirm` → `confirm_required`
   - 带 `confirm=true` → 真实执行命令并返回报告
   浏览器中的确认弹窗如因原生对话框无法自动化，如实记录未点击。

## 8. 停止条件

- `guard/run` 接受客户端任意路径，或非 dict 请求体被静默当成空对象。
- “运行验证”没有确认步骤，或 `confirm_required` 之前已经删报告、拿锁、起进程。
- `_guard_latest` 不校验 `handoff_id`、`guard_version`、报告路径归属，仍把旧报告
  当最新结果。
- `_guard_summary` 的异常冒泡，导致 `receive/apply`、`receive/continue`、
  `receive/state` 主结果失败。
- 源码模式调用 `sys.executable --guard`，或依赖当前工作目录找 `guard.py`。
- 页面把未安装钩子写成“已保护”，把未运行命令写成“通过”，或把 `fail` 写成
  “静态检查通过”。
- 任一验收测试失败且原因未定位。
- 需要修改 S6 或冻结测试才能通过。

## 9. 批准后的执行顺序

1. 改宿主 API、路径校验、报告校验和 best-effort 摘要。
2. 改页面 DOM、JS、CSS 和结果文案矩阵。
3. 增加 `test_phase6_host.py` 回归（含 confirm 无副作用、非 dict、旧报告回退）。
4. 跑两条验收命令。
5. 做真实浏览器/宿主检查并记录结果。
6. 汇报新增 API、页面改动、浏览器步骤与失败项样例。
