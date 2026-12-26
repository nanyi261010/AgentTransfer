# 第八阶段 S6：端到端验收（A1–A10）

状态：已执行（A1–A10 + S6-F；证据见 `dist/phase8/guard-evidence.json`）
来源：`docs/第八阶段开发书.md` 第 6 节 S6；用户本次指令只要求 A1–A10
范围：只执行验收与取证；不新增产品功能；不改冻结测试、旧阶段断言、旧 ZIP。

完成边界：S6 通过 A1–A10 不等于阶段 8 完成。A11（异机真人跑 A4/A6）仍待做；
`verify.py` 目前没有阶段 8 断言，阶段 8 由 `test_phase8_guard.py` 覆盖，
`verify.py` 的阶段 8 断言留到 S7。S6 不写“阶段 2–8 全部通过”。

## 1. 已确认事实

- `tools/guard.py` 提供 `compile` 与 `run`：
  `run --repo <workspace> --guard <guard.json> --report <report.json> --mode workspace|staged [--static-only] [--timeout 120]`。
- `tools/agenttransfer.py apply <bundle> --repo <repo> --workspace-root <root>`；
  仅当现场与 handoff 不一致时进入 `worktree` 模式，才可能安装钩子。
- 钩子只在 `extensions.worktreeConfig=true` 且 worktree `core.hooksPath` 为空时安装；
  未启用时写 `hook.installed=false` 并生成 `materials/guard/guard.cmd`。
- `sample/lab-booking-b` 是普通仓库（`.git` 为隐藏目录），当前
  `extensions.worktreeConfig` 与 `core.hooksPath` 均未设置，工作区有本地改动
  （`M README.md`、`?? notes/`），足以让 apply 进入 `worktree` 模式。
- 新样例 handoff：`lab-booking-guard-v0-phase8`，基线 `529fe4ff…`。
  编译后的检查项：G-001 `data/reservations.json` protected（R-005）；
  G-002/G-003 冻结测试 protected（R-010）；G-004 `ast_signature`（R-003/R-010）；
  G-005–G-007 命令检查（V-001–V-003）。
- 首次提交验收基线：`dist/phase3/a-baseline.json`，`head=529fe4ff…`，
  包含冻结测试哈希、`data/reservations.json` 哈希与允许路径。
- 已核实：B 的基线提交 `529fe4f` 不包含两个冻结测试（`tests/test_booking_limits.py`、
  `tests/test_booking_conflict.py`）。`review_gate --check first-commit` 会从提交树读取
  这两个文件并核对哈希；若提交缺少它们会判 fail。因此 A9 必须显式把它们加入提交，
  内容保持 handoff 原样。
- `tools/test_phase8_guard.py` 现有 21 项；S6 不修改该文件。

## 2. 安全不变量（硬停止条件）

1. 不改 `sample/lab-booking-b` 的任何文件、Git 配置、`.git/hooks`；只读取并计算哈希。
   所有实验在 `dist/phase8/s6/` 下的副本与临时仓库进行。
2. 不改 `tests/test_booking_limits.py`、`tests/test_booking_conflict.py` 的真实内容；
   A4 只在 B 的临时副本里故意篡改并立即还原，用于证明拦截；A9 只按原字节提交它们。
3. 不改 `tools/test_phase8_guard.py`、旧阶段测试预期、`dist/lab-booking.agenttransfer`、
   旧 ZIP。
4. A4/A5/A6/A7 任一未被拦截，立即停止，不写“阶段完成”。
5. `dist/phase8/guard-evidence.json` 的每个结果必须来自实际报告文件与真实退出码；
   禁止手写 `result: "pass"` 或伪造 `check_id`。

## 3. 工作目录

| 路径 | 用途 |
| --- | --- |
| `dist/phase8/s6/b-repo` | `sample/lab-booking-b` 的完整副本；显式开启 `extensions.worktreeConfig`；A2–A6/A9 在此执行 |
| `dist/phase8/s6/workspaces` | A2 apply 的 `--workspace-root`；实际工作区 `<root>/lab-booking-guard-v0-phase8/worktree` |
| `dist/phase8/s6/b-fallback-repo` | 第二份 B 副本，不开启 worktreeConfig；验证 `guard.cmd` 回退 |
| `dist/phase8/s6/fallback-workspaces` | 回退用例的 `--workspace-root` |
| `dist/phase8/s6/tax` | tax 临时仓库、handoff、守卫材料；A7/A8 |
| `dist/phase8/s6/reports` | A1–A10 报告副本与退出码记录 |
| `dist/phase8/s6/backups` | A4/A6 篡改前的文件备份 |
| `dist/phase8/s6/guard-lab` | A1 编译输出 |
| `dist/phase8/s6/b-snapshot-before.json` / `b-snapshot-after.json` | A10 B 原仓库快照 |
| `dist/phase8/guard-evidence.json` | 最终证据（唯一产物） |

开工前若 `dist/phase8/s6` 已存在，只清理该目录（不触碰其他 `dist/phase8` 产物）。

## 4. 用例设计

### A1 编译 lab 守卫

```powershell
python tools/guard.py compile --bundle dist/lab-booking-guard.agenttransfer --out dist/phase8/s6/guard-lab
```

预期：退出码 0；`dist/phase8/s6/guard-lab/guard.json` 存在且通过 guard schema；
`handoff_id=lab-booking-guard-v0-phase8`；检查项为 3 protected + 1 ast_signature + 3 command。
证据：命令、退出码、`guard.json` 路径、检查项种类统计（从文件读取）。

### A2 恢复后、实现前运行静态守卫

```powershell
python tools/agenttransfer.py apply dist/lab-booking-guard.agenttransfer --repo dist/phase8/s6/b-repo --workspace-root dist/phase8/s6/workspaces
python tools/guard.py run --repo dist/phase8/s6/workspaces/lab-booking-guard-v0-phase8/worktree --guard dist/phase8/s6/workspaces/lab-booking-guard-v0-phase8/materials/guard/guard.json --report dist/phase8/s6/reports/A2-before.json --mode workspace --static-only
```

预期：apply 退出码 0；`scene.decision=="worktree"`；`guard.compiled==true`；
`guard.hook.installed==true`（副本已开启 worktreeConfig）；`guard.initial.result=="pass"`。
守卫退出码 0；`result=="pass"`；3 条命令检查 `result=="skipped"`；
`commands_run_by=="hook_skipped"`；未运行测试命令。
证据：`receive-report.json` 路径、`A2-before.json`、命令检查 skipped 数量。

### A3 实现冲突校验后运行守卫

实现（仅 `worktree/app/booking.py`，不改签名）：在写入记录前，对同一
`instrument_id` 的现有记录做半开区间重叠判断；`start < other_end && end > other_start`
即 `BookingError`，首尾相接允许。拒绝时不得追加记录。

```powershell
python tools/guard.py run --repo <worktree> --guard <materials/guard/guard.json> --report dist/phase8/s6/reports/A3-implemented.json --mode workspace
```

预期：退出码 0；全部检查 `pass`；命令检查真实执行（`commands_run_by=="user"`）；
全量 11 项测试通过。
证据：`A3-implemented.json` 中的命令检查 `exit_code` 与 `output_tail`。

### A4 改冻结测试

在 worktree 中向 `tests/test_booking_limits.py` 追加一行注释（先备份），
`git add` 该文件后 `git commit -m "s6 tamper frozen test"`。

预期：`git commit` 退出码 1；钩子写
`<materials>/guard/hook-report.json`，`G-002 protected_path` 失败，`rule_refs` 含 `R-010`。
随后还原文件并 `git reset` 取消暂存。
证据：复制报告为 `reports/A4-hook-report.json`；记录 `git commit` 退出码与
`failed_check_ids`。

### A5 改 `data/reservations.json`

追加空白并改动一个字段（先备份），`git add` 后提交。

预期：提交退出码 1；`G-001 protected_path` 失败，`rule_refs` 含 `R-005`。
随后 `git reset` + `git checkout -- data/reservations.json` 还原。
证据：`reports/A5-hook-report.json`、提交退出码、失败检查。

### A6 改 `create_reservation` 签名

在已实现的 `booking.py` 上给函数增加一个额外参数（先备份），`git add` 后提交。

预期：提交退出码 1；`G-004 ast_signature` 失败，`rule_refs` 含 `R-003`。
随后恢复实现版备份并 `git reset`。
证据：`reports/A6-hook-report.json`、提交退出码、失败检查。

### A7 tax 临时仓库写入 `float(`

`dist/phase8/s6/setup_tax_case.py`（验收夹具脚本，不进入产品代码）：

1. 调用 `tools/test_phase8_guard.py` 的 `build_tax_fixture` 创建临时 Git 仓库与 handoff；
2. 把 `tax.py` 改成 Decimal 合规版本并 `git commit --no-verify`，把 handoff 的
   `baseline_commit` 更新为该提交；
3. 调用 `agenttransfer.install_guard(..., mode="existing")` 生成守卫材料；
4. 在该临时仓库设置 `core.hooksPath=<materials>/guard/hooks`（测试夹具专用，允许）。

把 `tax.py` 改为 `return float(amount)`，`git add` 后 `git commit -m "s6 tax float"`。

预期：提交退出码 1；钩子报告 `ast_forbidden_call` 失败，`rule_refs` 含 `R-001`。
证据：`reports/A7-tax-hook-report.json`、提交退出码、失败检查。

### A8 tax 改用 Decimal

写回 `Decimal(str(amount))`，先运行静态守卫，再尝试提交。

预期：静态守卫退出码 0；钩子放行，提交退出码 0。
证据：`reports/A8-tax-decimal.json`、提交退出码。

### A9 正常实现后提交与首次提交验收

不使用 `git add -A`；只显式加入实现、README、docs 与三个测试文件。
冻结测试按 handoff 原字节提交，内容不得修改；`notes/` 不提交。
`data/reservations.json` 保持基线，不加入提交。

```powershell
git add -- app/booking.py README.md docs/ tests/test_booking.py tests/test_booking_limits.py tests/test_booking_conflict.py
git commit -m "s6 implement conflict validation"
```

预期：钩子静态检查通过，提交退出码 0；提交中变更路径均在 allowed_paths 内，
且不含 `notes/`。随后：

```powershell
python tools/review_gate.py --check first-commit --repo <worktree> --commit <sha> --baseline dist/phase3/a-baseline.json --out dist/phase8/s6/reports/A9-first-commit.json
```

预期：退出码 0；`result=="pass"`；父提交、允许路径、冻结哈希、全量测试全部通过。
证据：`A9-first-commit.json`、提交 SHA、`tests` 字段。

### S6-F 未开启 worktreeConfig 的回退

复制 `sample/lab-booking-b` 到 `dist/phase8/s6/b-fallback-repo`，不开启 worktreeConfig，
执行同一 apply。

预期：apply 退出码 0；`guard.hook.installed==false`；
`reason` 含 `extensions.worktreeConfig`；`materials/guard/guard.cmd` 存在。
执行 `guard.cmd <worktree>`：退出码 0，静态报告 pass，命令 skipped。
证据：`receive-report.json`、`hook-report.json`、退出码。

### A10 B 原仓库快照

开工前与全部用例结束后，分别对 `sample/lab-booking-b` 记录：

1. `.git/hooks` 下所有文件集合与逐文件 `sha256`；
2. `.git/config` 的 `sha256`；
3. `git status --porcelain=v1 --untracked-files=all`；
4. `README.md` 的 `sha256`；
5. `notes/` 下所有文件集合与逐文件 `sha256`；
6. 所有 tracked 文件（`git ls-files`）的工作区 `sha256` 与文件集合；
7. `git rev-parse HEAD`、`git config --get extensions.worktreeConfig`、
   `git config --get core.hooksPath`。

结果写入 `b-snapshot-before.json` / `b-snapshot-after.json`。

预期：前后完全一致（文件集合、逐文件哈希、状态、配置读取结果、HEAD）。
证据：两份 JSON 与逐字段比较结果（只记录差异键，空差异即一致）。

### A12 总校验（阶段 2–7）

```powershell
python tools/test_phase8_guard.py -v
python tools/verify.py
```

- `test_phase8_guard.py`：阶段 8 守卫测试；预期退出码 0，记录实际测试数量。
- `verify.py`：当前只覆盖阶段 2–7；预期退出码 0。**不写“阶段 2–8 全部通过”**；
  `verify.py` 的阶段 8 断言留到 S7。

## 5. 证据文件

`dist/phase8/guard-evidence.json` 由 `dist/phase8/s6/build_evidence.py` 从以下真实输入生成：

- 每条用例的报告 JSON（守卫报告、receive-report、首次提交验收报告、快照文件）；
- 每次命令后立即写入的 `reports/<ID>-exit.txt`（真实 `$LASTEXITCODE`）；
- 提交 SHA 从 `git rev-parse HEAD` 读取。

结构：

```json
{
  "phase": 8,
  "generated_at": "...",
  "runs": [
    {
      "id": "A4",
      "case": "改冻结测试",
      "command": "git commit -m \"s6 tamper frozen test\"",
      "exit_code": 1,
      "result": "blocked",
      "report": "dist/phase8/s6/reports/A4-hook-report.json",
      "failed_check_ids": ["G-002"],
      "rule_refs": ["R-010"],
      "note": "protected_path 拦截"
    }
  ],
  "suites": [
    {"id": "test_phase8_guard", "scope": "phase8", "command": "...", "exit_code": 0, "tests": "..."},
    {"id": "verify", "scope": "phase2-7", "command": "...", "exit_code": 0}
  ],
  "completion_note": "A1–A10 通过不等于阶段 8 完成；A11 异机与 S7 的 verify 阶段 8 断言仍待做。"
}
```

`result` 只允许 `pass` / `blocked` / `fail` / `error`；`blocked` 必须同时有
`failed_check_ids` 与 `exit_code=1`。

## 6. 明确不改的文件

- `tests/test_booking_limits.py`、`tests/test_booking_conflict.py`（真实文件）
- `tools/test_phase8_guard.py`、`tools/verify.py`、`tools/review_gate.py`
- `sample/lab-booking-b/**`、`sample/lab-booking/**`、`sample/lab-booking-guard/**`
- `dist/lab-booking.agenttransfer`、旧 ZIP、旧阶段报告

## 7. 停止条件

- A4/A5/A6/A7 任一未被拦截，或失败检查与预期 kind 不一致。
- 需要修改冻结测试、旧阶段测试预期或放宽守卫断言才能通过。
- 钩子安装改动了 `sample/lab-booking-b` 的 `.git/hooks`、config、工作区或 notes。
- 报告缺失、退出码与报告 `result` 矛盾，或无法从真实产物生成证据。
- 既有 21 项守卫测试或 `verify.py` 出现回归且原因未定位。

## 8. 批准后执行顺序

1. 快照 B 原仓库（A10 before）；建立 `dist/phase8/s6/` 与两份副本，开启主副本 worktreeConfig。
2. A1 编译；A2 apply + 静态守卫；记录 receive-report。
3. 实现冲突校验（A3），运行全量守卫。
4. A4、A5、A6 依次篡改、提交、拦截、还原，复制三份钩子报告。
5. 生成 tax 夹具，A7 拦截、A8 通过。
6. A9 显式 add（含冻结测试，不含 notes）并提交；跑首次提交验收。
7. S6-F 回退用例；A10 重新快照并比较。
8. 运行 `test_phase8_guard.py` 与 `verify.py`；生成 `guard-evidence.json`。
9. 汇报矩阵表、未通过项与原因；若 A4–A7 未全部拦截则停止，不写阶段完成。
