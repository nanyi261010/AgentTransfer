"""Build the 0.5.0 local desktop release.

Inputs are the audited sample handoff plus the phase-6 real takeover records:
  dist/lab-booking.agenttransfer
  sample/lab-booking-handoff/handoff.json
  dist/routes/codex-to-trae.json
  dist/phase3/a-baseline.json
  dist/phase6/real-takeover.json
  dist/phase6/host-regression.json

Output:
  dist/desktop/AgentTransfer-0.5.0/       extracted, runnable folder
  dist/desktop/AgentTransfer-0.5.0.zip    final downloadable artifact
  dist/phase6/package-info.json           zip digest + expected values
  dist/desktop/AgentTransfer-0.4.1.*      previous release, kept untouched

Run: python tools/build_phase6_package.py
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
sys.path.insert(0, str(TOOLS))

from at_common import now_iso, render_evidence_md, render_handoff_md  # noqa: E402
from agenttransfer import read_bundle  # noqa: E402

PACKAGE_VERSION = "0.5.0"
PACKAGE_NAME = f"AgentTransfer-{PACKAGE_VERSION}"
DESKTOP = ROOT / "dist" / "desktop"
STAGING = DESKTOP / PACKAGE_NAME
ZIP_PATH = DESKTOP / f"{PACKAGE_NAME}.zip"
PHASE6 = ROOT / "dist" / "phase6"

A_REPO = ROOT / "sample" / "lab-booking"
BUNDLE = ROOT / "dist" / "lab-booking.agenttransfer"
HANDOFF = ROOT / "sample" / "lab-booking-handoff" / "handoff.json"
ROUTE = ROOT / "dist" / "routes" / "codex-to-trae.json"
BASELINE = ROOT / "dist" / "phase3" / "a-baseline.json"
INITIAL_FAILURE = ROOT / "dist" / "phase3" / "a-initial-failure.txt"
RECEIVE = ROOT / "dist" / "receive-report-first-run.json"
REAL_TAKEOVER = PHASE6 / "real-takeover.json"
REGRESSION = PHASE6 / "host-regression.json"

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
- handoff.json：与整个包同一份交接数据。

在应用里切到“发送（A）”：
1. A 的仓库选择 repo
2. handoff.json 选择本目录的 handoff.json
3. 生成预览 → 确认导出到一个新的 .agenttransfer
4. 切回“接手（B）”，用“在 B 端打开这个包”复验

不要在这里提交或 reset；它只是发送端样例。
"""


def guide(meta: dict) -> str:
    bundle = meta["bundle"]
    baseline = meta["baseline"]
    takeover = meta["reference_takeover"]
    return f"""# AgentTransfer 接手说明（本地应用 · 0.5.0）

> 样例：实验室仪器预约 · 路线：Codex → TRAE · 包版本 {PACKAGE_VERSION}
> 交接包 SHA-256：`{bundle['sha256']}`
> 基线：`{baseline['short_head']}` · 根提交：`{baseline['root_commit']}`

## 1. 启动

解压后进入 `{PACKAGE_NAME}`，双击 **`启动接手.cmd`**。它会启动本机宿主并用应用窗口打开工作台。不要只双击 `AgentTransfer.html`：那个文件是离线提示页，没有本地后端时只能显示说明，不能验包、恢复或导出。

宿主只监听 `127.0.0.1`，每次启动生成新的会话令牌；页面只能调用固定的本地操作，导入包里的命令和证据不会被当作命令执行。

## 2. B 端：从任意有效包接手

1. **打开交接**：点“选择交接包”，在原生文件选择器里选任意有效 `.agenttransfer`。后端完整校验 ZIP 结构、manifest、Schema、补丁、选中新文件和快照指纹，再显示真实接手卡。
2. **接手卡**：任务、规则、证据、Git 现场都来自这个包；规则可展开原文。旧规则和已放弃方案不会重新生效。
3. **关联仓库**：选择 B 已有的 Git 仓库；隔离工作区根默认在仓库旁的 `agenttransfer-workspaces`，也可以另选仓库外目录。点“只读预检”。后端会给出：
   - 现场一致：可直接使用原目录；
   - 有差异：在仓库外创建 `git worktree` 隔离恢复，B 原目录不动；
   - 已有可核实接手进度：优先“继续上次接手”，保留文件、暂存、未暂存和提交；
   - 选错仓库 / 缺基线 / 已有目录归属不清：停止，并给出下一步。
4. **确认恢复**：只有你在原生确认框点“是”后才写入。恢复后页面显示 `receive-report.json` 里的实际工作区、材料目录、接手指令和验收命令，不按目录名猜。
5. **继续接手**：点“复制接手指令”，再点“用 TRAE 打开”。TRAE 会打开报告里的实际工作区；在 TRAE 里新建会话并粘贴指令。先只读核对，再改允许范围。
6. **重复打开同一个包**：再次选择同一个包、同一个仓库和根目录，预检会显示“已有接手进度”，点“继续上次接手”即可。不会覆盖代码、不会重置提交；不要再次 apply。

## 3. A 端：预览与导出

切到左上角“发送（A）”：

1. A 的仓库选择 `a-sample\\repo`；
2. handoff.json 选择 `a-sample\\handoff.json`；
3. 点“生成预览”，核对项目、任务、暂存/未暂存/选中/留在本机、风险与快照指纹；
4. 点“确认导出”，用原生保存框选位置（支持中文和空格）。导出会重新计算并比对指纹；材料在预览后变化就拒绝落盘。已有同名文件会先确认，写入先到临时文件，回读验包通过后才替换；
5. 点“在 B 端打开这个包”，同一个应用会切回接手流程并重新验包。

## 4. 验收：两种结论分开

在“验收与记录”里：

- **工作区检查（提交前可跑）**：后端实际执行 `review_gate.py --check workspace`，显示冻结文件、接口签名和全量测试结果，并记录 `head_at_check` 与 `dirty`。页面写“工作区检查通过”只代表这一步。
- **指定首次提交验收（提交后）**：填入 40 位首次提交 SHA，后端要求单父、父=基线、改动只在允许范围、该提交中的冻结测试/数据未变，再用 `git archive` 独立副本实跑测试。只有这一步通过，才写“首次提交验收通过”。

本轮同机实测首次提交：`{takeover['commit'][:12]}…`（父 `{baseline['short_head']}`），11 个测试 OK。它是独立 Agent 子会话完成的，不是异机真人实测；应用真实打开了 TRAE 新窗口，但没有伪造用户可见的新 TRAE 会话 ID。

## 5. 包里有什么

| 路径 | 用途 |
| --- | --- |
| `启动接手.cmd` | 启动本地宿主和应用窗口 |
| `ui/` | 接手/发送工作台（HTML/CSS/JS） |
| `tools/agenttransfer_host.py` | 薄桌面宿主：本地 HTTP、原生选择器、单飞与结构化 API |
| `tools/agenttransfer.py` | 现有验包、预览、导出、恢复实现 |
| `tools/review_gate.py` | 工作区检查与首次提交验收 |
| `handoff.agenttransfer` | 实际交接包 |
| `baseline/` | 源码基线、冻结哈希、git bundle |
| `a-sample/` | A 端预览/导出用样例仓库和 handoff.json |
| `materials/` | 可直接阅读的接手卡与证据原文 |
| `evidence/` | 路线、初始失败、真实接手与回归记录 |
| `schema/` | v0 Schema |

## 6. 当前限制

- Windows 10/11，Python 3.10+（本包在 3.13 验证），Git 2.x；不需要 `pip install`，不联网。
- 这是 Python 标准库 + Tk 原生对话框 + 本地浏览器应用窗口的薄宿主，不是 Tauri/Electron 安装包。
- 原生文件/目录/保存对话框属于手工交互路径，自动化回归只覆盖固定 API。
- 异机、真人接手尚未实测；同机独立会话只作为体验与卡点证据。记录表在 `验收步骤.md`，结论未出时写“待实测”。
"""


def acceptance_doc(meta: dict) -> str:
    bundle = meta["bundle"]
    baseline = meta["baseline"]
    takeover = meta["reference_takeover"]
    return f"""# 验收步骤与记录表（0.5.0 本地应用）

> 对应包：`{PACKAGE_NAME}.zip` · 交接包 SHA-256：`{bundle['sha256']}`
> 基线：`{baseline['short_head']}` · 根提交：`{baseline['root_commit']}`
> 本轮真实首次提交（同机独立会话）：`{takeover['commit']}`

## 0. 校验下载件并启动

```powershell
Get-FileHash .\\{PACKAGE_NAME}.zip -Algorithm SHA256
```

与 `dist/phase6/package-info.json` 的 `zip.sha256` 对比。解压后进入 `{PACKAGE_NAME}`：

```powershell
python tools\\doctor.py
```

预期最后一行 `ENV OK`。然后双击 `启动接手.cmd`。工作台应显示“后端已连接”和 TRAE 路径（找不到 TRAE 时仍可用“打开工作区目录”）。

## 1. B 端：选包、接手卡、预检

1. 选 `handoff.agenttransfer`。预期：验包通过；handoff_id `{bundle['handoff_id']}`；快照 `{bundle['snapshot_fingerprint']}`；9 个包内文件。
2. 打开接手卡，确认剩余工作是“同一仪器时间段重叠校验，首尾相接允许”，冻结测试与不得改动项可见。
3. 选择 B 的已有仓库。没有仓库时：

```powershell
git clone baseline\\agenttransfer-lab-booking.bundle ..\\lab-booking-b
```

4. 工作区根选仓库外的目录，点“只读预检”。预期结论是“可隔离恢复”（B 有差异）或“现场一致”，并显示目标 worktree、材料目录和报告路径。此时磁盘上还没有创建 worktree。
5. 点“确认并恢复”，在原生确认框确认。预期：`APPLY OK`、三层 pass、`B original unchanged`，页面显示实际工作区、`instructions.md`、`handoff.md`、`evidence.md` 与报告路径。

## 2. 重复打开同一包

不要换包或换仓库，重新点“只读预检”。预期：“已有接手进度”，显示领先基线提交数、暂存/未暂存/未跟踪数量。点“继续上次接手”：

- 工作区仍是上一步的实际路径；
- 文件、暂存区和提交保持原样；
- 不出现 reset、不重新应用补丁、不覆盖已有内容。

## 3. 在 TRAE 继续并完成首次提交

1. 点“复制接手指令”，点“用 TRAE 打开”。TRAE 打开实际工作区新窗口。
2. 在 TRAE 新建会话，粘贴指令；先只读核对任务、规则、Git 现场。
3. 只在 `app/`、`tests/`、`README.md`、`docs/` 内完成剩余实现；不改两个冻结测试、不改 `data/reservations.json`、不改公共接口签名。
4. 运行：

```powershell
python -m unittest discover -s tests -q
```

预期 `Ran 11 tests` / `OK` / 退出码 0。然后 `git add -A`、创建一次提交、记录 40 位 SHA。首次提交父节点必须是 `{baseline['head']}`。

本轮参考结果：提交 `{takeover['commit']}`，父 `{takeover['parent']}`，11 个测试 OK；工作区检查和首次提交验收均通过。

## 4. 两段验收

- 点“运行工作区检查”。预期通过（或在实现前如实显示失败），记录 `head_at_check` 与 `dirty`。
- 填入首次提交 SHA，点“运行首次提交验收”。预期检查项：提交存在、单父、父=基线、允许路径、冻结测试/数据、独立副本、接口签名、全量测试。只有全部通过才显示 PASS。

两项结论必须分开：工作区检查通过不等于首次提交验收通过。

## 5. A 端预览与导出

1. 切到“发送（A）”。
2. A 仓库选 `a-sample\\repo`；handoff 选 `a-sample\\handoff.json`。
3. 生成预览：应看到暂存 2、未暂存 3、选中 4、留在本机 1（`scratch/试用记录.md`），指纹与本包 `{bundle['snapshot_fingerprint']}` 一致。
4. 确认导出到含中文/空格的路径。预期：先写临时文件，回读验包通过后替换；页面显示实际路径、字节、SHA-256 与指纹。
5. 点“在 B 端打开这个包”，应切回 B 并再次验包通过。

## 6. 失败与保护回归

| 场景 | 预期 |
| --- | --- |
| 损坏的 `.agenttransfer` | 验包失败，显示“不是有效的 .agenttransfer ZIP 文件”，不进入仓库预检 |
| 选一个无关 Git 仓库 | 预检“选错仓库”，不写入 |
| 仓库相同但缺基线提交 | 预检“缺少基线提交”，提示先获取基线 |
| 目标工作区目录已存在但归属不清 | 预检“已有目录归属不清”，apply 被拒绝，目录里的文件原样保留 |
| 包在打开后被改动 | 预检拒绝：“交接包在打开后发生了变化” |
| 重复点恢复 / 同时两次提交 | 宿主单飞：一次执行，另一次返回 `busy`；页面有遮罩 |
| 目标文件已存在 | 先弹原生确认；取消则不写 |
| 预览后材料变化 | 导出拒绝，提示重新预览 |
| 报告写入失败 | 显示实际工作区和“工作区已保留”，不删除 |

## 7. 记录表

| 项 | 实测值 |
| --- | --- |
| 接手人 / 是否参与开发 |  |
| 机器 / 系统 / Python / Git / TRAE 版本 |  |
| 开始 / 结束时间 / 总用时 |  |
| 首次卡点 |  |
| 环境帮助 |  |
| 业务解释（规则、历史数据、周末） |  |
| 是否需要人工改代码 |  |
| 工作区检查结果（head_at_check / dirty） |  |
| 首次提交 SHA |  |
| 首次提交验收结果 |  |
| A 预览/导出路径与 SHA-256 |  |
| 重复打开是否保留进度 |  |
| B 原目录是否未变 |  |
| 结论（待实测 / 通过 / 未通过） |  |

## 8. 结论口径

- 异机、真人结果未出时写“待实测”，不要用同机独立会话代替。
- 本轮证据：`evidence/phase6-real-takeover.json`、`evidence/phase6-host-regression.json`。
- 业务测试冻结字节保留；测试命令与退出码以实际输出为准。
"""


def readme_txt() -> str:
    return f"""AgentTransfer {PACKAGE_VERSION} 本地接手应用（样例）
1. 启动接手.cmd            启动本地宿主和应用窗口（主入口）
2. ui/                     接手（B）与发送（A）工作台
3. tools/                  本地宿主、验包/预览/导出/恢复、验收门、环境检查
4. handoff.agenttransfer   实际交接包
5. baseline/               源码基线（git bundle + 源码快照 + 冻结哈希）
6. a-sample/               A 端预览/导出样例仓库与 handoff.json
7. materials/              可读接手卡与证据原文
8. evidence/               路线、初始失败、真实接手与回归记录
9. schema/                 v0 Schema
10. 验收步骤.md            两段验收、失败矩阵与记录表
11. 检查环境.cmd           双击运行 doctor.py
12. SHA256SUMS.txt         包内文件摘要

先双击“启动接手.cmd”，不要只打开 AgentTransfer.html（那是离线提示页）。
B 端：选包 → 看接手卡 → 选已有仓库 → 只读预检 → 确认恢复 → 用 TRAE 打开。
重复打开同一个包会优先继续已有接手，保留代码和提交。
A 端：在同一个应用里选仓库和 handoff.json → 预览 → 导出 → 切回 B 打开。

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


def main() -> None:
    for required in (
        BUNDLE, HANDOFF, ROUTE, BASELINE, INITIAL_FAILURE, RECEIVE,
        REAL_TAKEOVER, REGRESSION, UI_SRC / "index.html", UI_SRC / "host.css",
        UI_SRC / "host.js", UI_SRC / "history-view.js", BASE_CSS, HOST_TOOL,
    ):
        if not required.exists():
            raise SystemExit(f"缺少输入: {required}")

    bundle_data = read_bundle(BUNDLE)
    handoff = bundle_data["handoff"]
    manifest = bundle_data["manifest"]
    route = load(ROUTE)
    baseline_raw = load(BASELINE)
    receive = load(RECEIVE)
    takeover = load(REAL_TAKEOVER)
    regression = load(REGRESSION)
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
        "limits": [
            "Python 标准库 + Tk 原生对话框 + 本地浏览器应用窗口；不是原生安装包。",
            "原生文件/目录/保存对话框属于手工交互路径。",
            "同机独立会话不能替代异机真人实测。",
            "没有用户可见的新 TRAE 会话 ID；应用真实打开了新 TRAE 窗口。",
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
        "3. handoff.json：原始数据\n"
        "4. 恢复后由后端生成 receive-report.json；页面直接读取报告里的实际路径。\n"
        "5. handoff.md 的“验证”是完成后目标；接手前 A 为 11 tests / 2 failures（见 evidence/a-initial-failure.txt）。\n",
    )

    # 2) Source baseline.
    base = STAGING / "baseline"
    base.mkdir()
    git("bundle", "create", str(base / "agenttransfer-lab-booking.bundle"), "--all", cwd=A_REPO)
    git("archive", "--format=zip", f"--output={base / 'source-baseline.zip'}", baseline["head"], cwd=A_REPO)
    write(base / "source-baseline.json", dump(baseline))
    write(base / "README.txt", baseline_readme())

    # 3) Evidence copies.
    evidence = STAGING / "evidence"
    copy(INITIAL_FAILURE, evidence / "a-initial-failure.txt")
    copy(ROUTE, evidence / "route-codex-to-trae.json")
    copy(RECEIVE, evidence / "receive-report-phase2.json")
    copy(HANDOFF, evidence / "handoff.json")
    copy(REAL_TAKEOVER, evidence / "phase6-real-takeover.json")
    copy(REGRESSION, evidence / "phase6-host-regression.json")
    write(
        evidence / "README.txt",
        "源工程证据副本：A 的初始失败、Codex → TRAE 路线、第二阶段接收报告、\n"
        "本轮真实接手记录（同机独立会话）与本地宿主回归记录。\n"
        "同机记录不能替代异机真人实测。\n",
    )

    # 4) Backend and host.
    for name in ("agenttransfer.py", "at_common.py", "mini_schema.py", "review_gate.py", "env_check.py", "missing_view.py", "doctor.py", "agenttransfer_host.py"):
        copy(ROOT / "tools" / name, STAGING / "tools" / name)
    for name in ("handoff.v0.schema.json", "bundle.v0.schema.json"):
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
        "files": files,
        "notes": [
            "package-manifest.json 不列出自身与 SHA256SUMS.txt。",
            "所有文件按 UTF-8 与原始字节保存；路径使用 /。",
            "宿主是 Python 标准库 + Tk + 本地应用窗口，不是原生安装包。",
            "a-sample/repo 是 A 端预览/导出样例，不是 B 的接手仓库。",
            "a-sample/repo/.git/index 是 Git 易变索引（首次使用会刷新 stat 缓存），不列入 package-manifest 与 SHA256SUMS；其余文件均校验。",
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

    # 10) Publish the zip atomically and record its digest outside the package.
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
        "baseline": {key: baseline[key] for key in ("head", "root_commit", "test_hashes", "data_file")},
        "reference_takeover": meta["reference_takeover"],
        "host_regression": {
            "suite": regression["automated_suite"],
            "cases": regression["automated_cases"],
            "a_flow": regression["a_flow"],
        },
        "files": files,
        "acceptance_expected": {
            "first_commit_parent": baseline["head"],
            "tests": "11 tests / OK / exit 0",
            "review_gate": "pass",
            "b_original_unchanged": True,
            "frozen_tests_unchanged": True,
            "repeat_open_preserves_progress": True,
        },
    }
    PHASE6.mkdir(parents=True, exist_ok=True)
    write(PHASE6 / "package-info.json", dump(info))

    print("PACKAGE OK")
    print("folder ", STAGING)
    print("zip    ", ZIP_PATH)
    print("bytes  ", info["zip"]["bytes"])
    print("sha256 ", info["zip"]["sha256"])
    print("bundle ", meta["bundle"]["sha256"])
    print("files  ", len(files))
    print("info   ", PHASE6 / "package-info.json")


if __name__ == "__main__":
    main()
