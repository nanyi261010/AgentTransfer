# Tasks：运行时依赖清单（阶段 11 追加）

> 依据：`docs/phase11-runtime-dependencies/spec.md`
> 状态：已完成（验证结果见 `docs/第十一阶段源内指令与工具结果报告.md` 4.6 节）

## T1 常量与扫描函数

- [x] 1.1 在 `tools/passport.py` 增加 `RUNTIME_DEPENDENCIES_PATH`、`RUNTIME_DEPENDENCIES_DIR`、`RUNTIME_DEPENDENCIES_FILES_DIR`、大小限制、`DEPENDENCY_FILE_CANDIDATES`。
- [x] 1.2 `RUNTIME_PATHS` 追加 `RUNTIME_DEPENDENCIES_PATH`。
- [x] 1.3 实现 `build_runtime_dependencies(root, repo)`：unavailable / missing / partial / available 四种状态，原文字节落盘，记录 path/ecosystem/kind/bytes/sha256。
- [x] 1.4 确保不递归、不读已安装包目录、不执行子进程、不访问网络。

## T2 接入 detach 与报告

- [x] 2.1 `write_runtime` 增加 `repo` 参数，返回 `dependencies` 与合并后的 `files`。
- [x] 2.2 `detach_codex` 传入 `repo`；`detach_legacy` 保持无 repo（unavailable）。
- [x] 2.3 `runtime_report` 输出 `runtime["dependencies"]`。
- [x] 2.4 `_runtime_warnings` 增加 unavailable / missing / partial 三类警告。
- [x] 2.5 `missing_fields` 增加依赖缺项说明。
- [x] 2.6 `render_inspect` 增加运行时依赖行。

## T3 attach 材料

- [x] 3.1 实现 `_copy_runtime_dependencies(passport, materials)`。
- [x] 3.2 `_write_workspace_only_materials` 调用并合并文件列表。
- [x] 3.3 `attach_generic` 调用并合并 `report["files"]`。
- [x] 3.4 `attach_trae_workspace` 在 project / workspace_only 两种模式下复制依赖材料。
- [x] 3.5 `build_runtime_readme_md` 增加依赖状态与边界说明。

## T4 测试

- [x] 4.1 新增 `tools/test_phase11_runtime_dependencies.py`（6 项测试，见 spec 第 6 节）。
- [x] 4.2 断言不含 `node_modules/`、`.venv/`。
- [x] 4.3 断言 checksums 覆盖依赖文档与文件。
- [x] 4.4 断言 `installed/resolved/replayed` 均为 false。

## T5 回归与文档

- [x] 5.1 `python tools\test_phase11_runtime_dependencies.py`
- [x] 5.2 `python tools\test_phase9_passport_s4.py`
- [x] 5.3 `python tools\test_phase9_passport_s3.py`
- [x] 5.4 `python tools\test_phase11_passport_workspace_only.py`
- [x] 5.5 `python tools\test_phase11_project_passport_import.py`
- [x] 5.6 `python tools\review_gate.py --check workspace --repo sample/verify-runs/phase3-codex-to-trae --baseline dist/phase3/a-baseline.json`
- [x] 5.7 在 `docs/第十一阶段源内指令与工具结果报告.md` 追加 S7：改动、验证命令、实际测试数、结论 `full_agent_transfer=false` 不变。
- [x] 5.8 不运行最终 `verify.py`、不发布、不写 A11 通过。
