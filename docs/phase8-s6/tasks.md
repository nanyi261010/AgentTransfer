# S6 执行任务清单

- [x] T1 生成 B 原仓库快照 `b-snapshot-before.json`：hooks 逐文件哈希、config、status、README、notes、全部 tracked 文件、HEAD 与 worktree 配置
- [x] T2 建立 `dist/phase8/s6/`、B 主副本（开启副本 worktreeConfig）、回退副本、备份目录
- [x] T3 A1：`guard.py compile --bundle` 输出到 `s6/guard-lab`，记录 handoff_id 与检查项统计
- [x] T4 A2：apply 到 `s6/workspaces`，确认 hook.installed=true、initial=pass；静态守卫写 `reports/A2-before.json`
- [x] T5 A3：在 worktree 实现同仪器重叠校验（不改签名），全量守卫写 `reports/A3-implemented.json`
- [x] T6 A4：篡改冻结测试、提交被拦截、复制 `reports/A4-hook-report.json`、还原
- [x] T7 A5：篡改 `data/reservations.json`、提交被拦截、复制 `reports/A5-hook-report.json`、还原
- [x] T8 A6：篡改 `create_reservation` 签名、提交被拦截、复制 `reports/A6-hook-report.json`、还原
- [x] T9 A7/A8：生成 tax 夹具；float 提交被拦截（`A7-tax-hook-report.json`）；Decimal 通过（`A8-tax-decimal.json`）并提交放行
- [x] T10 A9：显式 add `app/booking.py README.md docs/ tests/test_booking.py tests/test_booking_limits.py tests/test_booking_conflict.py`（不含 notes、不含 data），提交放行；`review_gate --check first-commit` 写 `reports/A9-first-commit.json`
- [x] T11 S6-F：未开启 worktreeConfig 的副本 apply；`guard.cmd` 回退退出 0
- [x] T12 A10：重新生成 B 原仓库快照 `b-snapshot-after.json` 并逐字段比较
- [x] T13 运行 `python tools/test_phase8_guard.py -v`（阶段 8）与 `python tools/verify.py`（阶段 2–7），记录退出码
- [x] T14 用真实报告与退出码生成 `dist/phase8/guard-evidence.json`，注明 A1–A10 不等于阶段 8 完成
- [x] T15 汇报矩阵表（ID、结果、退出码、报告路径、失败 check_id）；A4–A7 未全部拦截则停止

验收门槛：A4/A5/A6/A7 全部 `blocked` 且 `failed_check_ids` 与预期 kind 一致；
A8/A9 通过；A10 快照前后一致；两条验收命令退出码 0。
