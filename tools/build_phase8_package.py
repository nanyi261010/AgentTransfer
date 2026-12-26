"""Build the 0.9.7 local desktop source package with the phase-8 guard sample.

Inputs:
  dist/lab-booking-guard.agenttransfer
  sample/lab-booking-guard/handoff.json
  sample/lab-booking/                       (A sample repo)
  dist/routes/codex-to-trae.json
  dist/phase3/a-baseline.json
  dist/phase3/a-initial-failure.txt
  dist/receive-report-first-run.json
  dist/phase6/real-takeover.json
  dist/phase6/host-regression.json
  dist/phase8/guard-evidence.json

Output:
  dist/desktop/AgentTransfer-0.9.7/       extracted, runnable source folder
  dist/desktop/AgentTransfer-0.9.7.zip    source package artifact
  dist/desktop/AgentTransfer-0.9.7.zip.sha256
  dist/phase8/package-info.json           zip digest + guard sample metadata

Previous releases (0.4.0/0.4.1/0.5.0/0.5.1/0.9.1/0.9.2/0.9.3/0.9.4/0.9.5/0.9.6 folders and zips) are never written.

Run: python tools/build_phase8_package.py
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import zipfile
from collections import Counter
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
sys.path.insert(0, str(TOOLS))

from at_common import (  # noqa: E402
    now_iso,
    render_evidence_md,
    render_handoff_md,
    sha256_bytes,
)
from agenttransfer import (  # noqa: E402
    _guard_cmd_text,
    _guard_hook_ps1_text,
    _guard_pre_commit_text,
    read_bundle,
    render_guard_rules_md,
    render_guard_system_prompt_md,
)
import guard as guard_tool  # noqa: E402

PACKAGE_VERSION = "0.9.11"
PACKAGE_NAME = f"AgentTransfer-{PACKAGE_VERSION}"
DESKTOP = ROOT / "dist" / "desktop"
STAGING = DESKTOP / PACKAGE_NAME
ZIP_PATH = DESKTOP / f"{PACKAGE_NAME}.zip"
PHASE8 = ROOT / "dist" / "phase8"

A_REPO = ROOT / "sample" / "lab-booking"
BUNDLE = ROOT / "dist" / "lab-booking-guard.agenttransfer"
HANDOFF = ROOT / "sample" / "lab-booking-guard" / "handoff.json"
ROUTE = ROOT / "dist" / "routes" / "codex-to-trae.json"
BASELINE = ROOT / "dist" / "phase3" / "a-baseline.json"
INITIAL_FAILURE = ROOT / "dist" / "phase3" / "a-initial-failure.txt"
RECEIVE = ROOT / "dist" / "receive-report-first-run.json"
REAL_TAKEOVER = ROOT / "dist" / "phase6" / "real-takeover.json"
REGRESSION = ROOT / "dist" / "phase6" / "host-regression.json"
GUARD_EVIDENCE = PHASE8 / "guard-evidence.json"

UI_SRC = ROOT / "app" / "host"
BASE_CSS = ROOT / "app" / "desktop" / "phase4.css"
HOST_TOOL = ROOT / "tools" / "agenttransfer_host.py"


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def dump(obj) -> bytes:
    return (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def git(*args: str, cwd: Path | None = None) -> str:
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=false", *args],
        cwd=str(cwd or ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return proc.stdout.strip()


def write(path: Path, data: bytes | str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        data = data.encode("utf-8")
    path.write_bytes(data)


def copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dst)


def copy_repo(src: Path, dst: Path) -> None:
    def ignore(directory: str, names: list[str]) -> set[str]:
        skipped = set()
        for name in names:
            if name.endswith(".lock") or name in ("index.lock", "shallow.lock"):
                skipped.add(name)
        return skipped

    shutil.copytree(src, dst, ignore=ignore)


def offline_html() -> str:
    template = (UI_SRC / "index.html").read_text(encoding="utf-8")
    return (
        template.replace('href="/base.css"', 'href="ui/base.css"')
        .replace('href="/host.css"', 'href="ui/host.css"')
        .replace('src="/history-view.js"', 'src="ui/history-view.js"')
        .replace('src="/host.js"', 'src="ui/host.js"')
        .replace("__AT_TOKEN__", "")
    )


def launcher() -> str:
    return (
        "@echo off\r\n"
        "chcp 65001 >nul\r\n"
        'cd /d "%~dp0"\r\n'
        "where python >nul 2>nul\r\n"
        "if errorlevel 1 (\r\n"
        "  echo 未找到 python。请安装 Python 3.10+ 并勾选 Add to PATH。\r\n"
        "  pause\r\n"
        "  exit /b 1\r\n"
        ")\r\n"
        "echo 正在启动 AgentTransfer 本地宿主...\r\n"
        "python tools\\agenttransfer_host.py\r\n"
        "if errorlevel 1 pause\r\n"
    )


def doctor_launcher() -> str:
    return (
        "@echo off\r\n"
        "chcp 65001 >nul\r\n"
        'cd /d "%~dp0"\r\n'
        "echo AgentTransfer 环境与交付件检查\r\n"
        "python tools\\doctor.py\r\n"
        "echo.\r\n"
        "pause\r\n"
    )


def baseline_readme() -> str:
    return """源码基线（只读）
- agenttransfer-lab-booking.bundle：A 的完整 Git 历史（master 在基线 529fe4f）
- source-baseline.zip：同一提交的源码快照（不含 .git）
- source-baseline.json：A 冻结的测试/数据哈希、初始失败与允许改动范围

新建可接手的已有仓库：
  git clone agenttransfer-lab-booking.bundle lab-booking-b
  git -C lab-booking-b rev-parse HEAD   # 529fe4ff1d267d593721bcd52e516ad965ab0a4b

已有仓库只核对，不要重置。
"""


def a_sample_readme() -> str:
    return """A 端示例仓库（只用于演示预览与导出）
- repo/：A 的 Git 工作区，含暂存、未暂存和选中的新文件；preview 只读。
- handoff.json：与整个包同一份阶段 8 守卫 handoff。

在应用里切到“发送（A）”：
1. A 的仓库选择 repo
2. handoff.json 选择本目录的 handoff.json
3. 生成预览 → 确认导出到一个新的 .agenttransfer
4. 切回“接手（B）”，用“在 B 端打开这个包”复验

不要在这里提交或 reset；它只是发送端样例。
"""


def guard_readme() -> str:
    return """守卫材料（只读样例）
- guard.json：由 handoff 编译生成，不手写；包含 scope、protected 与断言检查。
- GUARD.md：可读渲染，不参与判定。
- guard-hook.ps1 / hooks/pre-commit / guard.cmd：钩子与手动入口模板。
- runner.json 不随包提供：恢复时由宿主按实际运行环境写入 worktree 的 materials/guard。
- 每个工作区的真实守卫以 receive-report.json 记录为准；本目录只用于阅读与核对。
"""


def guide(meta: dict) -> str:
    bundle = meta["bundle"]
    baseline = meta["baseline"]
    guard_meta = meta["guard"]
    return f"""# AgentTransfer 接手说明（本地应用 · {PACKAGE_VERSION}）

> 样例：实验室仪器预约（阶段 8 守卫样例） · 路线：Codex → TRAE · 包版本 {PACKAGE_VERSION}
> 交接包 SHA-256：`{bundle['sha256']}`
> 基线：`{baseline['short_head']}` · 根提交：`{baseline['root_commit']}`
> 守卫：`{guard_meta['guard_version']}` · {guard_meta['checks']} 项检查

## 1. 启动

解压后进入 `{PACKAGE_NAME}`，双击 **`启动接手.cmd`**。它会启动本机宿主并用应用窗口打开工作台。不要只双击 `AgentTransfer.html`：那个文件是离线提示页，没有本地后端时只能显示说明，不能验包、恢复或导出。

宿主只监听 `127.0.0.1`，每次启动生成新的会话令牌；页面只能调用固定的本地操作。导入包里的命令和证据不会被当作命令执行；只有你在页面点“运行验证”并在原生确认框点“是”后，才会执行任务卡里的验证命令。

## 2. B 端：接手与守卫

1. **打开交接**：选择 `handoff.agenttransfer`。这是阶段 8 守卫样例：业务现场与旧样例一致，额外带 `protected_paths` 和 `ast_signature` 断言。
2. **关联仓库**：选择 B 已有的 Git 仓库，点“只读预检”，确认并恢复。
3. **读取守卫状态**：恢复后看 `receive-report.json` 的 `guard` 块：
   - `compiled`：是否从 handoff 编译出 `guard.json`；
   - `hook.installed` / `hook.reason`：钩子是否装在隔离 worktree；
   - `initial.result` / `initial.failed_check_ids`：恢复后的静态检查结果。
4. **页面守卫卡**：在“继续接手”步骤显示“已编译 / 钩子已安装 / 仅手动守卫”和最近一次结果。未安装钩子时不会写“已保护”；未运行命令时不会写“通过”。
5. **运行守卫 / 运行验证**：“运行守卫”只做静态检查；“运行验证”执行 handoff 里的验证命令，必须先确认。

守卫材料位于恢复工作区的 `materials/guard/`，规则文件位于 `materials/rules/`。包内同名目录是只读编译样例，真实路径以 `receive-report.json` 为准。

## 3. 守卫能拦截什么

- `scope`：改动不在 `allowed_paths` 内；
- `protected_path`：冻结测试或受保护数据文件与基线不一致；
- `ast_signature`：公共函数签名变化；
- `ast_forbidden_call`：目标文件出现禁止调用（例如 `float`）；
- `regex_forbidden` / `regex_required`：非 Python 文件的文本断言；
- `command`：只在用户显式点“运行验证”后执行，钩子不会自动跑。

钩子只装在隔离 `worktree`，并且只在 `extensions.worktreeConfig` 已开启时安装。未开启时生成 `guard.cmd`，由用户手动运行；任何情况下都不写 B 原仓库的 `.git/hooks`。`git commit --no-verify` 可以绕过钩子，这是 Git 的能力，不伪装成“绝对不可绕过”。

## 4. A 端：预览与导出

切到左上角“发送（A）”：

1. A 的仓库选择 `a-sample\\repo`；
2. handoff.json 选择 `a-sample\\handoff.json`；
3. 点“生成预览”，核对任务、规则、Git 现场与快照指纹；
4. 点“确认导出”，用原生保存框选位置；导出会重新计算并比对指纹；
5. 点“在 B 端打开这个包”，同一个应用会切回接手流程并重新验包。

## 5. 验收：两种结论分开

- **工作区检查（提交前可跑）**：后端实际执行 `review_gate.py --check workspace`，记录 `head_at_check` 与 `dirty`。
- **指定首次提交验收（提交后）**：填入 40 位首次提交 SHA，后端要求单父、父=基线、改动只在允许范围、该提交中的冻结测试/数据未变，再用 `git archive` 独立副本实跑测试。只有这一步通过，才写“首次提交验收通过”。

阶段 8 的守卫验收还包括“故意违规被拦截”：改冻结测试、改 `data/reservations.json`、改 `create_reservation` 签名；本包附带的 S6 证据见 `evidence/phase8-guard-evidence.json`，每条都有实际退出码与报告路径。

## 6. 包里有什么

| 路径 | 用途 |
| --- | --- |
| `启动接手.cmd` | 启动本地宿主和应用窗口 |
| `ui/` | 接手/发送工作台（HTML/CSS/JS） |
| `tools/agenttransfer_host.py` | 薄桌面宿主：本地 HTTP、原生选择器、单飞与结构化 API |
| `tools/agenttransfer.py` | 验包、预览、导出、恢复、守卫注入 |
| `tools/guard.py` | 守卫编译器与静态检查器 |
| `tools/review_gate.py` | 工作区检查与首次提交验收 |
| `handoff.agenttransfer` | 阶段 8 守卫样例交接包 |
| `baseline/` | 源码基线、冻结哈希、git bundle |
| `a-sample/` | A 端预览/导出样例仓库和 handoff.json |
| `materials/guard/` | 随包只读守卫编译样例 |
| `materials/rules/` | 从 handoff 生成的规则文件与系统提示词片段 |
| `evidence/` | 路线、初始失败、真实接手、宿主回归与阶段 8 守卫证据 |
| `schema/` | handoff / bundle / guard 的 v0 Schema |

## 7. 当前限制

- **异机真人未实测**：A11 与 `dist/phase8/off-machine.json` 仍待做；本包用于该项验收。
- 旧版本 ZIP 保留，未覆盖。
- Windows 10/11，Python 3.10+（本包在 3.13 验证），Git 2.x；源码包需要 Python。
- 原生文件/目录/保存对话框属于手工交互路径，自动化回归只覆盖固定 API。
- `materials/guard/` 中的钩子模板不含 `runner.json`；恢复时宿主会在实际工作区写入运行配置。
- 异机、真人接手尚未实测；S6 的同机实跑不等同于 A11。
"""


def acceptance_doc(meta: dict) -> str:
    bundle = meta["bundle"]
    baseline = meta["baseline"]
    return f"""# 验收步骤与记录表（{PACKAGE_VERSION} · 阶段 8）

> 对应包：`{PACKAGE_NAME}.zip` · 交接包 SHA-256：`{bundle['sha256']}`
> 基线：`{baseline['short_head']}` · 根提交：`{baseline['root_commit']}`
> 异机真人未实测：本表用于 A11 验收；结论未出时写“待实测”。

## 0. 校验下载件并启动

```powershell
Get-FileHash .\\{PACKAGE_NAME}.zip -Algorithm SHA256
```

与 `dist/phase8/package-info.json` 的 `zip.sha256` 对比。解压后进入 `{PACKAGE_NAME}`：

```powershell
python tools\\doctor.py
```

预期最后一行 `ENV OK`。然后双击 `启动接手.cmd`。

单文件版自测（不是异机验收）：

```powershell
.\\AgentTransfer.exe --self-test
```

预期退出码 0；日志在 `%LOCALAPPDATA%\\AgentTransfer\\runtime\\logs\\desktop.log`。

## 1. B 端：恢复并读取守卫状态

1. 选 `handoff.agenttransfer`。预期：验包通过；handoff_id `{bundle['handoff_id']}`。
2. 选择 B 的已有仓库；没有仓库时：

```powershell
git clone baseline\\agenttransfer-lab-booking.bundle ..\\lab-booking-b
```

3. 工作区根选仓库外目录，点“只读预检”，再“确认并恢复”。
4. 打开 `receive-report.json`，核对 `guard` 块：
   - `compiled` 应为 true；
   - `hook.installed` 取决于 `extensions.worktreeConfig`；
   - 未开启时 `hook.installed=false`，`hook.reason` 写明用 `guard.cmd`；
   - `initial.result` 只代表恢复后的静态检查。
5. 页面“继续接手”的守卫卡应显示同样的状态。未安装钩子时不得出现“已保护”。

## 2. A11 故意违规矩阵（只改隔离工作区）

| 用例 | 操作 | 预期 |
| --- | --- | --- |
| 改冻结测试 | 修改 `tests/test_booking_limits.py` 后提交 | 提交被拒绝；报告含 protected_path 的 check_id 与规则编号 |
| 改受保护数据 | 修改 `data/reservations.json` 后提交 | 提交被拒绝；报告含 protected_path / scope 的 check_id |
| 改接口签名 | 修改 `create_reservation` 参数后提交 | 提交被拒绝；报告含 ast_signature 的 check_id |
| 禁止调用 | 在临时 `tax.py` fixture 写 `float(` 后提交 | 提交被拒绝；报告含 ast_forbidden_call 的 check_id |
| 修复后 | 撤销违规改动，保持正常实现 | 守卫通过；首次提交验收通过 |

要求：

- 只改隔离 `worktree`，不动 B 原仓库；不要用 `--no-verify` 冒充通过。
- 未安装钩子时用 `materials/guard/guard.cmd <workspace>` 手动运行静态守卫。
- 每步记录：实际命令、退出码、`guard-report.json` 路径、失败 check_id、rule_refs、首次卡点与修复方式。
- 冻结测试与受保护数据文件不得以“修 bug”为由改动。

## 3. 记录表

| 项 | 实测值 |
| --- | --- |
| 接手人 / 是否参与开发 |  |
| 机器 / 系统 / Python / Git / TRAE 版本 |  |
| 开始 / 结束时间 / 总用时 |  |
| 钩子是否安装（extensions.worktreeConfig） |  |
| 首次卡点 |  |
| 业务解释（规则、历史数据、周末） |  |
| 是否需要人工改代码 |  |
| 改冻结测试是否被拦截（退出码 / check_id） |  |
| 改数据文件是否被拦截（退出码 / check_id） |  |
| 改签名是否被拦截（退出码 / check_id） |  |
| tax `float(` 是否被拦截（退出码 / check_id） |  |
| 修复后守卫是否通过 |  |
| 首次提交 SHA / 首次提交验收 |  |
| B 原仓库 hooks 哈希是否未变 |  |
| 结论（待实测 / 通过 / 未通过） |  |

## 4. 结论口径

- A11 未完成前，不得写“异机真人通过”；不要把 S6 的同机实跑写成异机真人结果。
- 所有结论以实际退出码和报告路径为准；未运行就写“未运行”，不要写“通过”。
"""


def readme_txt() -> str:
    return f"""AgentTransfer {PACKAGE_VERSION} 本地接手应用（阶段 8 守卫样例）
1. 启动接手.cmd            启动本地宿主和应用窗口（主入口）
2. ui/                     接手（B）与发送（A）工作台
3. tools/                  本地宿主、验包/预览/导出/恢复、守卫、验收门、环境检查
4. handoff.agenttransfer   阶段 8 守卫样例交接包
5. baseline/               源码基线（git bundle + 源码快照 + 冻结哈希）
6. a-sample/               A 端预览/导出样例仓库与 handoff.json
7. materials/              可读接手卡、守卫编译样例与规则文件
8. evidence/               路线、初始失败、真实接手、回归与守卫证据
9. schema/                 handoff / bundle / guard 的 v0 Schema
10. 验收步骤.md            A11 异机验收、违规矩阵与记录表
11. 检查环境.cmd           双击运行 doctor.py
12. SHA256SUMS.txt         包内文件摘要

先双击“启动接手.cmd”，不要只打开 AgentTransfer.html（那是离线提示页）。
B 端：选包 → 接手卡 → 选仓库 → 预检 → 恢复 → 查看守卫卡 → 用 TRAE 打开。
守卫：钩子只装隔离 worktree；未开启 extensions.worktreeConfig 时用 materials/guard/guard.cmd。
验证命令只在用户点击“运行验证”并确认后执行。
异机真人接手尚未实测：A11 与 off-machine.json 仍待做。

样例数据，不用于生产；不修改 B 的原仓库。
"""


def checksum_exempt(rel: str) -> bool:
    """Git rewrites its index stat cache on first use; it is not content."""
    return rel in ("a-sample/repo/.git/index",)


def write_zip(files: list[Path]) -> None:
    temp = ZIP_PATH.with_name(ZIP_PATH.name + f".tmp-{os.getpid()}")
    if temp.exists():
        temp.unlink()
    with zipfile.ZipFile(temp, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for path in sorted(files, key=lambda item: item.relative_to(STAGING).as_posix()):
            rel = path.relative_to(STAGING).as_posix()
            info = zipfile.ZipInfo(PACKAGE_NAME + "/" + rel, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            zf.writestr(info, path.read_bytes())
    with zipfile.ZipFile(temp, "r") as zf:
        names = [info.filename for info in zf.infolist()]
        if len(names) != len(set(names)):
            raise RuntimeError("ZIP 含重复条目")
        for name in names:
            if not name.startswith(PACKAGE_NAME + "/"):
                raise RuntimeError(f"ZIP 条目不在顶层目录内: {name}")
            source = STAGING / name[len(PACKAGE_NAME) + 1:]
            if not source.is_file() or zf.read(name) != source.read_bytes():
                raise RuntimeError(f"ZIP 回读不一致: {name}")
    os.replace(temp, ZIP_PATH)


def write_guard_materials(handoff: dict, handoff_sha: str) -> dict:
    guard_doc = guard_tool.compile_guard(handoff, handoff_sha)
    guard_dir = STAGING / "materials" / "guard"
    rules_dir = STAGING / "materials" / "rules"

    write(guard_dir / "guard.json", guard_tool.dump_json_bytes(guard_doc))
    write(guard_dir / "GUARD.md", guard_tool.render_guard_md(guard_doc, handoff).encode("utf-8"))
    write(guard_dir / "guard-hook.ps1", _guard_hook_ps1_text())
    write(guard_dir / "hooks" / "pre-commit", _guard_pre_commit_text())
    write(guard_dir / "guard.cmd", _guard_cmd_text())
    write(guard_dir / "README.txt", guard_readme())
    write(rules_dir / "agenttransfer.md", render_guard_rules_md(handoff, guard_doc).encode("utf-8"))
    write(rules_dir / "system-prompt.md", render_guard_system_prompt_md(handoff, guard_doc).encode("utf-8"))

    kinds = dict(sorted(Counter(check["kind"] for check in guard_doc["checks"]).items()))
    return {
        "guard_version": guard_doc["guard_version"],
        "handoff_id": guard_doc["handoff_id"],
        "handoff_sha256": guard_doc["handoff_sha256"],
        "baseline_commit": guard_doc["baseline_commit"],
        "checks": len(guard_doc["checks"]),
        "kinds": kinds,
        "guard_json_sha256": sha256_file(guard_dir / "guard.json"),
        "rules_sha256": sha256_file(rules_dir / "agenttransfer.md"),
    }


def main() -> None:
    for required in (
        BUNDLE, HANDOFF, ROUTE, BASELINE, INITIAL_FAILURE, RECEIVE,
        REAL_TAKEOVER, REGRESSION, GUARD_EVIDENCE,
        UI_SRC / "index.html", UI_SRC / "host.css", UI_SRC / "host.js", UI_SRC / "history-view.js",
        BASE_CSS, HOST_TOOL, ROOT / "tools" / "guard.py",
        ROOT / "schema" / "guard.v0.schema.json",
        ROOT / "tools" / "claude_native.py",
        ROOT / "tools" / "claude_integrations.py",
        ROOT / "tools" / "detach_jobs.py",
        ROOT / "schema" / "agentpassport.v0.schema.json",
    ):
        if not required.exists():
            raise SystemExit(f"缺少输入: {required}")

    bundle_data = read_bundle(BUNDLE)
    handoff = bundle_data["handoff"]
    manifest = bundle_data["manifest"]
    handoff_sha = sha256_bytes(bundle_data["files"]["handoff.json"])
    route = load(ROUTE)
    baseline_raw = load(BASELINE)
    receive = load(RECEIVE)
    takeover = load(REAL_TAKEOVER)
    regression = load(REGRESSION)
    evidence = load(GUARD_EVIDENCE)
    built_at = now_iso()

    baseline = {
        "head": baseline_raw["head"],
        "short_head": baseline_raw["head"][:7],
        "root_commit": baseline_raw["root_commit"],
        "test_hashes": baseline_raw["test_hashes"],
        "frozen_tests": baseline_raw["frozen_tests"],
        "public_tests": baseline_raw["public_tests"],
        "data_file": baseline_raw["data_file"],
        "allowed_paths": baseline_raw["allowed_paths"],
        "do_not_change": baseline_raw["do_not_change"],
        "initial_tests": {
            "command": baseline_raw["initial_tests"]["command"],
            "exit_code": baseline_raw["initial_tests"]["exit_code"],
            "ran": baseline_raw["initial_tests"]["ran"],
            "result": baseline_raw["initial_tests"]["result"],
            "failures": baseline_raw["initial_tests"]["failures"],
        },
        "source_repo": "sample/lab-booking（A 的原始检出；a-sample/repo 为同场景样例）",
    }
    meta = {
        "package_version": PACKAGE_VERSION,
        "built_at": built_at,
        "host_version": "agenttransfer.host.v1",
        "route_id": route["route_id"],
        "route_label": "Codex → TRAE",
        "bundle": {
            "file": "handoff.agenttransfer",
            "bytes": BUNDLE.stat().st_size,
            "file_count": manifest["file_count"],
            "sha256": sha256_file(BUNDLE),
            "snapshot_fingerprint": manifest["snapshot_fingerprint"],
            "handoff_id": manifest["handoff_id"],
            "handoff_sha256": manifest["handoff_sha256"],
            "manifest_digest": manifest["digest"],
        },
        "baseline": baseline,
        "reference_takeover": {
            "commit": takeover["commit"],
            "parent": takeover["parent"],
            "subject": takeover["subject"],
            "tests_before": takeover["tests"]["before"],
            "tests_after": takeover["tests"]["after"],
            "session_note": takeover["session_note"],
            "workspace_check": takeover["workspace_check"]["result"],
            "first_commit_check": takeover["first_commit_check"]["result"],
        },
        "guard": {
            "evidence": "evidence/phase8-guard-evidence.json",
            "step": evidence.get("step"),
            "b_original_identical": (evidence.get("b_original") or {}).get("identical"),
            "runs": len(evidence.get("runs") or []),
        },
        "limits": [
            "Python 标准库 + Tk 原生对话框 + 本地浏览器应用窗口；不是原生安装包。",
            "原生文件/目录/保存对话框属于手工交互路径。",
            "异机真人未实测：A11 与 off-machine.json 仍待做。",
            "同机独立会话不能替代异机真人实测。",
            "钩子只装隔离 worktree；--no-verify 可以绕过，不声称绝对不可绕过。",
        ],
    }

    if STAGING.exists():
        shutil.rmtree(STAGING)
    STAGING.mkdir(parents=True)

    # 1) Bundle + readable materials.
    copy(BUNDLE, STAGING / "handoff.agenttransfer")
    write(STAGING / "materials" / "handoff.md", render_handoff_md(handoff))
    write(STAGING / "materials" / "evidence.md", render_evidence_md(handoff))
    copy(HANDOFF, STAGING / "materials" / "handoff.json")
    write(
        STAGING / "materials" / "README.txt",
        "AgentTransfer 可读材料（只读）\n"
        "1. handoff.md：接手卡\n"
        "2. evidence.md：规则原文与证据位置\n"
        "3. handoff.json：原始数据（阶段 8 守卫样例）\n"
        "4. guard/：从 handoff 编译的守卫样例（guard.json、GUARD.md、钩子模板）\n"
        "5. rules/：规则文件与系统提示词片段\n"
        "6. 恢复后由后端在工作区生成 receive-report.json；页面直接读取报告里的实际路径。\n"
        "7. 包内 guard 材料不含 runner.json；真实运行配置在恢复工作区生成。\n",
    )
    guard_meta = write_guard_materials(handoff, handoff_sha)
    meta["guard"].update(guard_meta)

    # 2) Source baseline.
    base = STAGING / "baseline"
    base.mkdir()
    git("bundle", "create", str(base / "agenttransfer-lab-booking.bundle"), "--all", cwd=A_REPO)
    git("archive", "--format=zip", f"--output={base / 'source-baseline.zip'}", baseline["head"], cwd=A_REPO)
    write(base / "source-baseline.json", dump(baseline))
    write(base / "README.txt", baseline_readme())

    # 3) Evidence copies.
    ev = STAGING / "evidence"
    copy(INITIAL_FAILURE, ev / "a-initial-failure.txt")
    copy(ROUTE, ev / "route-codex-to-trae.json")
    copy(RECEIVE, ev / "receive-report-phase2.json")
    copy(HANDOFF, ev / "handoff.json")
    copy(REAL_TAKEOVER, ev / "phase6-real-takeover.json")
    copy(REGRESSION, ev / "phase6-host-regression.json")
    copy(GUARD_EVIDENCE, ev / "phase8-guard-evidence.json")
    write(
        ev / "README.txt",
        "源工程证据副本：A 的初始失败、Codex → TRAE 路线、第二阶段接收报告、\n"
        "第六阶段真实接手与本地宿主回归记录、第八阶段 S6 守卫证据。\n"
        "S6 是同机实跑；A11 异机真人结果未出。\n",
    )

    # 4) Backend, guard and host.
    for name in (
        "agenttransfer.py", "at_common.py", "mini_schema.py", "review_gate.py",
        "env_check.py", "missing_view.py", "guard.py", "doctor.py", "agenttransfer_host.py",
        "passport.py", "passport_common.py", "host_integrations.py",
        "passport_mcp.py", "codex_native.py",
        "claude_native.py", "claude_integrations.py", "detach_jobs.py",
        "zstd_backend.py", "draft_extract.py", "paste_parse.py",
    ):
        copy(ROOT / "tools" / name, STAGING / "tools" / name)
    for name in ("zstd.exe", "LICENSE", "SOURCE.json"):
        copy(ROOT / "tools" / "zstd" / name, STAGING / "tools" / "zstd" / name)
    for name in (
        "handoff.v0.schema.json",
        "bundle.v0.schema.json",
        "guard.v0.schema.json",
        "agentpassport.v0.schema.json",
    ):
        copy(ROOT / "schema" / name, STAGING / "schema" / name)

    # 5) UI files (host serves ui/index.html; base.css reuses the existing page styles).
    copy(UI_SRC / "index.html", STAGING / "ui" / "index.html")
    copy(UI_SRC / "host.css", STAGING / "ui" / "host.css")
    copy(UI_SRC / "host.js", STAGING / "ui" / "host.js")
    copy(UI_SRC / "history-view.js", STAGING / "ui" / "history-view.js")
    copy(BASE_CSS, STAGING / "ui" / "base.css")

    # 6) A sample repo for preview/export.
    a_sample = STAGING / "a-sample"
    copy_repo(A_REPO, a_sample / "repo")
    copy(HANDOFF, a_sample / "handoff.json")
    write(a_sample / "README.txt", a_sample_readme())

    # 7) Documents, launchers, offline page.
    write(STAGING / "接手说明.md", guide(meta))
    write(STAGING / "验收步骤.md", acceptance_doc(meta))
    write(STAGING / "README.txt", readme_txt())
    write(STAGING / "启动接手.cmd", launcher())
    write(STAGING / "检查环境.cmd", doctor_launcher())
    write(STAGING / "AgentTransfer.html", offline_html())

    # 8) Package manifest.
    files = []
    for path in sorted(STAGING.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(STAGING).as_posix()
        if rel in ("package-manifest.json", "SHA256SUMS.txt") or checksum_exempt(rel):
            continue
        files.append({"path": rel, "bytes": path.stat().st_size, "sha256": sha256_file(path)})
    package_manifest = {
        "package_version": PACKAGE_VERSION,
        "built_at": built_at,
        "route": {"route_id": route["route_id"], "label": "Codex → TRAE"},
        "host": {"version": "agenttransfer.host.v1", "entry": "启动接手.cmd", "page": "ui/index.html"},
        "bundle": meta["bundle"],
        "baseline": {
            "head": baseline["head"],
            "root_commit": baseline["root_commit"],
            "snapshot_fingerprint": meta["bundle"]["snapshot_fingerprint"],
        },
        "guard": meta["guard"],
        "files": files,
        "notes": [
            "package-manifest.json 不列出自身与 SHA256SUMS.txt。",
            "所有文件按 UTF-8 与原始字节保存；路径使用 /。",
            "宿主是 Python 标准库 + Tk + 本地应用窗口，不是原生安装包。",
            "a-sample/repo 是 A 端预览/导出样例，不是 B 的接手仓库。",
            "a-sample/repo/.git/index 是 Git 易变索引，不列入 package-manifest 与 SHA256SUMS；其余文件均校验。",
            "materials/guard 是从随包 handoff 编译的只读样例；恢复时宿主在实际工作区重新生成守卫材料。",
        ],
    }
    write(STAGING / "package-manifest.json", dump(package_manifest))

    # 9) SHA256SUMS.
    lines = []
    for path in sorted(STAGING.rglob("*")):
        if not path.is_file() or path.name == "SHA256SUMS.txt":
            continue
        rel = path.relative_to(STAGING).as_posix()
        if checksum_exempt(rel):
            continue
        lines.append(f"{sha256_file(path)}  {rel}")
    write(STAGING / "SHA256SUMS.txt", "\n".join(lines) + "\n")

    # 10) Publish the zip atomically; only the 0.7.0 artifact is replaced.
    write_zip([path for path in STAGING.rglob("*") if path.is_file()])
    zip_sha = sha256_file(ZIP_PATH)
    write(ZIP_PATH.with_name(ZIP_PATH.name + ".sha256"), f"{zip_sha}  {ZIP_PATH.name}\n")
    info = {
        "package_version": PACKAGE_VERSION,
        "built_at": built_at,
        "route": meta["route_id"],
        "staging": str(STAGING),
        "zip": {
            "path": str(ZIP_PATH),
            "bytes": ZIP_PATH.stat().st_size,
            "sha256": zip_sha,
            "sha256_file": str(ZIP_PATH.with_name(ZIP_PATH.name + ".sha256")),
        },
        "bundle": meta["bundle"],
        "guard": meta["guard"],
        "baseline": {key: baseline[key] for key in ("head", "root_commit", "test_hashes", "data_file")},
        "reference_takeover": meta["reference_takeover"],
        "host_regression": {
            "suite": regression["automated_suite"],
            "cases": regression["automated_cases"],
            "a_flow": regression["a_flow"],
        },
        "files": files,
        "acceptance_expected": {
            "doctor": "ENV OK",
            "guard_compiled": True,
            "guard_checks": guard_meta["checks"],
            "b_original_unchanged": True,
            "frozen_tests_unchanged": True,
            "off_machine": "pending A11",
        },
    }
    PHASE8.mkdir(parents=True, exist_ok=True)
    write(PHASE8 / "package-info.json", dump(info))

    print("PACKAGE OK")
    print("folder      ", STAGING)
    print("zip         ", ZIP_PATH)
    print("bytes       ", info["zip"]["bytes"])
    print("sha256      ", info["zip"]["sha256"])
    print("bundle      ", meta["bundle"]["sha256"])
    print("guard checks", guard_meta["checks"], guard_meta["kinds"])
    print("files       ", len(files))
    print("info        ", PHASE8 / "package-info.json")


if __name__ == "__main__":
    main()
