# Spec：运行时依赖清单（阶段 11 追加）

> 状态：待批准
> 范围：Codex → TRAE 单链路追加能力；不改变既有判定口径
> 关联：`docs/第十一阶段源内指令与工具结果开发书.md`、`tools/passport.py`

## 1. 目标

detach 时只读扫描来源仓库**根目录**的常见依赖清单/lockfile，把原文存入 Passport，并让 inspect、attach 如实展示其状态。目标是让接手方能看见“源现场声明了哪些依赖”，而不是把依赖装好或解析出版本。

## 2. 事实口径（不可越过）

1. 只记录仓库根目录已存在的清单原文；不递归扫描子目录。
2. 只读：不安装、不解析依赖、不访问网络、不读取已安装包目录（`node_modules/`、`.venv/`、`site-packages/` 等）。
3. 不做自动重放；attach 只复制清单原文到材料目录。
4. 无 `--repo` 时写 `unavailable`，原因 `repo_not_provided`；仓库根目录无清单时写 `missing`，原因 `no_dependency_manifest_found`。两者都不得写成“已捕获”。
5. 超过大小限制、符号链接等未捕获文件进入 `excluded`，状态降为 `partial`，不得静默丢弃。
6. 不修改冻结测试、`data/reservations.json`、既有 handoff schema、Passport schema。
7. A11 异机真人验收不在本规格内；不得写“通过”。

## 3. 新增文件与位置

Passport 内新增：

- `runtime/dependencies.json`
- `runtime/dependencies/files/<原始文件名>`

`runtime/dependencies.json` 文档契约（`agentpassport.runtime_dependencies.v0`）：

```json
{
  "schema_version": "agentpassport.runtime_dependencies.v0",
  "status": "available | partial | missing | unavailable",
  "captured_at": "<ISO-8601>",
  "source": "repo_root_scan",
  "scope": "repo_root",
  "reason": null,
  "detail": "只记录仓库根目录依赖清单原文；未安装、未解析、未重放。",
  "files": [
    {
      "path": "requirements.txt",
      "ecosystem": "python",
      "kind": "manifest",
      "bytes": 123,
      "sha256": "sha256:<64 hex>",
      "stored_path": "runtime/dependencies/files/requirements.txt"
    }
  ],
  "excluded": [],
  "file_count": 1,
  "total_bytes": 123,
  "installed": false,
  "resolved": false,
  "replayed": false,
  "limitations": []
}
```

`excluded` 行固定为 `{"path": "<name>", "reason": "symlink | file_too_large | total_size_limit"}`。

## 4. 代码改动（精确到函数）

### 4.1 `tools/passport.py` 常量

在既有 `RUNTIME_*` 常量后新增：

- `RUNTIME_DEPENDENCIES_PATH = "runtime/dependencies.json"`
- `RUNTIME_DEPENDENCIES_DIR = "runtime/dependencies"`
- `RUNTIME_DEPENDENCIES_FILES_DIR = "runtime/dependencies/files"`
- `DEPENDENCY_MAX_FILE_BYTES = 20 * 1024 * 1024`
- `DEPENDENCY_MAX_TOTAL_BYTES = 64 * 1024 * 1024`
- `DEPENDENCY_FILE_CANDIDATES`：仓库根目录固定候选清单，元素为 `(文件名, ecosystem, kind)`：
  - python：`requirements.txt`、`pyproject.toml`、`poetry.lock`、`Pipfile`、`Pipfile.lock`、`setup.py`、`setup.cfg`、`environment.yml`
  - node：`package.json`、`package-lock.json`、`npm-shrinkwrap.json`、`yarn.lock`、`pnpm-lock.yaml`
  - rust：`Cargo.toml`、`Cargo.lock`
  - go：`go.mod`、`go.sum`
  - java：`pom.xml`、`build.gradle`、`build.gradle.kts`、`gradle.lockfile`
  - ruby：`Gemfile`、`Gemfile.lock`
  - php：`composer.json`、`composer.lock`
  - dart：`pubspec.yaml`、`pubspec.lock`
  - swift：`Package.swift`、`Package.resolved`
  - cpp：`vcpkg.json`、`conanfile.txt`、`conanfile.py`
- `kind` 取值：文件名含 `lock` 或属于 `go.sum`、`Package.resolved`、`npm-shrinkwrap.json`、`gradle.lockfile` 的记为 `lockfile`，其余为 `manifest`。
- `RUNTIME_PATHS` 追加 `RUNTIME_DEPENDENCIES_PATH`（保持 checksum 覆盖）。

### 4.2 新函数 `build_runtime_dependencies(root, repo)`

签名：`build_runtime_dependencies(root: Path, repo: Path | str | None) -> dict`

行为：

1. `repo is None`：写 `status=unavailable`、`reason=repo_not_provided`、`detail` 明确“未提供仓库根目录，未扫描依赖清单”；返回 summary（含 `files=[RUNTIME_DEPENDENCIES_PATH]`）。
2. `repo` 不是目录：写 `status=unavailable`、`reason=repo_missing`。
3. 遍历 `DEPENDENCY_FILE_CANDIDATES`，仅检查 `Path(repo)/name`：
   - 不存在：跳过；
   - 符号链接：`excluded`，`reason=symlink`；
   - 文件字节数 > `DEPENDENCY_MAX_FILE_BYTES`：`excluded`，`reason=file_too_large`；
   - 累计超过 `DEPENDENCY_MAX_TOTAL_BYTES`：`excluded`，`reason=total_size_limit`；
   - 其余读取原始字节，写入 `root/runtime/dependencies/files/<name>`，记录 `bytes`、`sha256`（带 `sha256:` 前缀）、`stored_path`。
4. 状态：有 `excluded` → `partial`；否则有捕获文件 → `available`；否则 → `missing`。
5. `reason`：`partial` → `dependency_file_limits`；`missing` → `no_dependency_manifest_found`；其余 `null`。
6. 始终写 `runtime/dependencies.json`，返回 summary：
   `status`、`path`、`source`、`reason`、`file_count`、`ecosystems`（排序去重）、`excluded_count`、`total_bytes`、`installed=false`、`resolved=false`、`replayed=false`、`files`。

### 4.3 `write_runtime`

签名追加 `repo: Path | str | None = None`。

- 调用 `dependencies = build_runtime_dependencies(root, repo)`。
- 返回值新增 `"dependencies": dependencies`。
- `"files"` 合并 `dependencies["files"]`。
- `detach_legacy` 调用不传 `repo`（保持 `unavailable`）。
- `detach_codex` 调用传入 `repo=repo`；是否传入与 `capture_git` 无关（`--capture-git` 只控制 Git 快照）。

### 4.4 `runtime_report`

读取 `RUNTIME_DEPENDENCIES_PATH`，新增：

```json
"dependencies": {
  "status": "available | partial | missing | unavailable",
  "source": "repo_root_scan",
  "reason": null,
  "file_count": 2,
  "ecosystems": ["node", "python"],
  "excluded_count": 0,
  "total_bytes": 321,
  "installed": false,
  "resolved": false,
  "replayed": false
}
```

缺文件时按 `unavailable` 输出，不伪造。

### 4.5 `_runtime_warnings`

新增：

- `runtime_dependencies_unavailable`
- `runtime_dependencies_missing`
- `runtime_dependencies_partial`

### 4.6 `missing_fields`

新增：

- `status=unavailable` → `runtime_dependencies: unavailable（未提供 --repo，未扫描依赖清单）`
- `status=missing` → `runtime_dependencies: missing（仓库根目录没有常见 manifest/lockfile）`
- `status=partial` → `runtime_dependencies: partial（部分依赖清单因限制未捕获）`

### 4.7 `build_runtime_readme_md`

新增一行（不写绝对路径）：

- `- 运行时依赖：status=<status>，文件数=<n>，生态=<a,b>，只记录清单原文，未安装/未解析/未重放`
- `- 依赖清单目录：runtime/dependencies/files/（attach 时随材料复制）`

### 4.8 attach 材料复制

新增 `_copy_runtime_dependencies(passport: Path, materials: Path) -> list[str]`：

1. 复制 `runtime/dependencies.json`（若存在）。
2. 复制 `runtime/dependencies/files/**` 下所有普通文件，保持相对路径。
3. 返回复制成功的相对路径列表；不读取/复制其他路径。

调用点：

- `_write_workspace_only_materials`：写完 `runtime/README.md` 后调用，返回列表合并进 `files`。
- `attach_generic`：写完 `runtime/README.md` 后调用，返回列表合并进 `report["files"]`。
- `attach_trae_workspace`：`extract_materials`（有 handoff）或 `_write_workspace_only_materials`（无 handoff）完成后调用；有 handoff 时将返回列表追加进 `material_files`。

### 4.9 `render_inspect`

新增一行：

`- 运行时依赖：status=<status>，文件数=<n>，生态=<...>（只记录清单原文，未安装/未解析/未重放）`

## 5. 明确不改

- `schema/agentpassport.v0.schema.json`：不新增 fidelity 层。依赖清单属于 runtime 事实，不进入 `fidelity.layers`。
- `schema/handoff.v0.schema.json`：不改。
- 冻结测试、`data/reservations.json`、`dist/` 下既有验收物：不动。
- 不新增 CLI 参数；复用 `--repo`。
- 不实现 `.zst` 解压、TRAE detach、Claude Code、原生 Session、A11、发布。

## 6. 测试

新增 `tools/test_phase11_runtime_dependencies.py`，至少覆盖：

1. `test_codex_detach_records_root_manifests`
   - 在 fixture 仓库写入 `requirements.txt`、`package-lock.json`，并创建 `node_modules/`、`.venv/` 干扰目录；
   - detach 后 `status=available`，`file_count=2`，`ecosystems` 含 `python/node`；
   - 存储文件字节与源一致，`sha256` 与文档一致；
   - `manifest.checksums` 覆盖 `runtime/dependencies.json` 与两个存储文件；
   - 不含 `node_modules/`、`.venv/` 路径；
   - `installed/resolved/replayed` 全为 `false`。
2. `test_codex_detach_without_repo_is_unavailable`
   - `status=unavailable`，`reason=repo_not_provided`；
   - inspect `missing` 含 `runtime_dependencies`，warnings 含 `runtime_dependencies_unavailable`。
3. `test_codex_detach_without_manifests_is_missing`
   - 空仓库 → `status=missing`，`reason=no_dependency_manifest_found`，warning `runtime_dependencies_missing`。
4. `test_generic_attach_copies_dependency_materials`
   - `attach_generic` 后输出目录存在 `runtime/dependencies.json` 与 `runtime/dependencies/files/requirements.txt`，字节一致，`report["files"]` 含这些相对路径。
5. `test_legacy_detach_dependencies_is_explicit`
   - legacy 无 repo → `status=unavailable`，文档存在且被 checksum 覆盖，inspect 不出现“已捕获”表述。

## 7. 验证命令与通过标准

按顺序执行，全部退出码 0：

```powershell
python tools\test_phase11_runtime_dependencies.py
python tools\test_phase9_passport_s4.py
python tools\test_phase9_passport_s3.py
python tools\test_phase11_passport_workspace_only.py
python tools\test_phase11_project_passport_import.py
python tools\review_gate.py --check workspace --repo sample/verify-runs/phase3-codex-to-trae --baseline dist/phase3/a-baseline.json
```

通过标准：

- 新测试全部 OK；
- 阶段 9 S4、阶段 11 既有测试无回归；
- `review_gate.py` 返回 PASS（或既有允许结论，不得新增失败）；
- `python -c "import json,pathlib; ..."` 不适用；以测试内 `pc.validate_passport()` 校验 checksums 为准；
- 报告文档追加 S7，写明测试数量、实际命令、实际结果；不写 A11 通过。

## 8. 需要批准

批准后按 `tasks.md` 顺序实施；不再扩大范围。
