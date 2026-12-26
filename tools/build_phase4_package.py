"""Build the portable desktop takeover package (current release).

Inputs are the audited Codex -> TRAE route from phases 2/3:
  dist/lab-booking.agenttransfer
  sample/lab-booking-handoff/handoff.json
  dist/routes/codex-to-trae.json
  dist/phase3/a-baseline.json

Output:
  dist/desktop/AgentTransfer-0.4.1/       extracted, runnable folder
  dist/desktop/AgentTransfer-0.4.1.zip    final downloadable artifact
  dist/phase5/package-info.json           zip digest + expected acceptance values
  dist/desktop/AgentTransfer-0.4.0.*      previous release, kept untouched

Run: python tools/build_phase4_package.py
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

from at_common import now_iso, render_evidence_md, render_handoff_md, sha256_bytes  # noqa: E402
from agenttransfer import read_bundle  # noqa: E402

PACKAGE_VERSION = "0.4.1"
PACKAGE_NAME = f"AgentTransfer-{PACKAGE_VERSION}"
DESKTOP = ROOT / "dist" / "desktop"
STAGING = DESKTOP / PACKAGE_NAME
ZIP_PATH = DESKTOP / f"{PACKAGE_NAME}.zip"
PHASE5 = ROOT / "dist" / "phase5"

A_REPO = ROOT / "sample" / "lab-booking"
BUNDLE = ROOT / "dist" / "lab-booking.agenttransfer"
HANDOFF = ROOT / "sample" / "lab-booking-handoff" / "handoff.json"
ROUTE = ROOT / "dist" / "routes" / "codex-to-trae.json"
BASELINE = ROOT / "dist" / "phase3" / "a-baseline.json"
INITIAL_FAILURE = ROOT / "dist" / "phase3" / "a-initial-failure.txt"
RECEIVE = ROOT / "dist" / "receive-report-first-run.json"

APP_TEMPLATE = ROOT / "app" / "desktop" / "phase4.html"
APP_CSS = ROOT / "app" / "desktop" / "phase4.css"
APP_JS = ROOT / "app" / "desktop" / "phase4.js"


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


def build_html(meta: dict, handoff: dict) -> str:
    template = APP_TEMPLATE.read_text(encoding="utf-8")
    css = APP_CSS.read_text(encoding="utf-8")
    js = APP_JS.read_text(encoding="utf-8")
    payload = json.dumps(
        {"meta": meta, "handoff": handoff, "baseline": meta["baseline"]},
        ensure_ascii=False,
        separators=(",", ":"),
    ).replace("<", "\\u003c")
    return (
        template.replace("/*__AT_CSS__*/", css)
        .replace("__AT_DATA__", payload)
        .replace("/*__AT_JS__*/", js)
    )


def one_page_guide(meta: dict) -> str:
    bundle = meta["bundle"]
    baseline = meta["baseline"]
    return f"""# AgentTransfer 接手说明（一页）

> 样例：实验室仪器预约 · 路线：Codex → TRAE · 包版本 {PACKAGE_VERSION}
> 交接包 SHA-256：`{bundle['sha256']}`
> 基线：`{baseline['short_head']}` · 根提交：`{baseline['root_commit']}`
> 下载旁的 `AgentTransfer-{PACKAGE_VERSION}.zip.sha256` 用于校验 ZIP 本身。

## 这个包是什么

A 把当前任务、规则原文、证据和 Git 现场装进 `handoff.agenttransfer`。B 用自己已有的 Git 仓库接收；工具优先核对根提交与基线，不一致时在仓库外建 `git worktree` 恢复，B 的原目录不会被覆盖。

## 包里有什么

| 路径 | 用途 |
| --- | --- |
| `AgentTransfer.html` | 离线接手工作台：验包、看接手卡、生成命令和接手指令、记录用时 |
| `handoff.agenttransfer` | 实际交接包（{bundle['bytes']:,} 字节，{bundle['file_count']} 个文件） |
| `baseline/` | 源码基线：git bundle、基线源码快照、冻结哈希 |
| `tools/` | 接收 CLI、只读验收门、环境检查；只用 Python 标准库 |
| `schema/` | handoff / bundle 的 v0 Schema |
| `materials/` | 可直接阅读的接手卡与证据原文（只读） |
| `验收步骤.md` | 逐步验收、预期值和常见卡点 |
| `SHA256SUMS.txt` | 包内文件摘要 |

## 六步接手

1. **先验包**：解压后进入 `AgentTransfer-{PACKAGE_VERSION}` 文件夹，双击 `AgentTransfer.html`，选择 `handoff.agenttransfer`，看到“通过”再继续；也可以双击 `检查环境.cmd`。
2. **看接手卡**：在当前任务里确认剩余工作是“同一仪器时间段重叠校验、首尾相接允许”，并确认冻结测试和不得改动项。
3. **关联仓库**：在包目录打开 PowerShell，先运行

   ```powershell
   python tools\\agenttransfer.py inspect handoff.agenttransfer
   git -C "<B 仓库>" rev-parse HEAD
   ```

   已有仓库的 HEAD 应为 `{baseline['short_head']}`，`git log --format=%H --reverse` 第一条应为 `{baseline['root_commit']}`。然后运行

   ```powershell
   python tools\\agenttransfer.py apply handoff.agenttransfer --repo "<B 仓库>" --workspace-root "<仓库外的工作区目录>"
   ```

   成功时看到 `APPLY OK`、三层 `pass`、`B original unchanged`，并得到 `worktree` 与 `materials` 两个路径。
4. **读取实际接收报告**：回到 `AgentTransfer.html`，在“读取实际接收报告”选择 apply 生成的 `receive-report.json`。页面会核对 `result`、`handoff_id` 和 `bundle.sha256`，然后用报告里的 `next.open_directory`、`next.instruction_file` 等实际路径生成接手与验收命令。**不要按目录名猜路径。**
   - 如果报告显示 `repeat: true`，说明目标目录在 apply 开始前已存在，工具保留了原工作区的文件、暂存区、未暂存改动和提交。页面会显示“已有接手进度”；继续用该工作区，不要 reset，也不要再次 apply。
   - 如果 apply 提示目标目录存在但归属无法核实，工具会停止并保留目录。按提示人工确认，或换一个全新的 `--workspace-root`。
5. **在 TRAE 继续**：用 TRAE 打开报告里的实际工作区，新会话粘贴页面“复制接手指令”。先只读核对，再改 `app/` 等允许范围；不要改冻结测试、`data/reservations.json` 和公共接口签名。worktree 是 detached HEAD，直接提交即可；接手前 11 个测试 2 失败是起点，完成目标为 11 个 OK。
6. **两段验收**：
   - **工作区检查（可在提交前）**：

     ```powershell
     python tools\\review_gate.py --check workspace --repo "<报告中的实际工作区>" --baseline baseline\\source-baseline.json --out ..\\agenttransfer-accept\\workspace-check.json
     ```

     看到 `REVIEW GATE PASS (workspace)`；报告记录 `head_at_check` 和 `dirty`。
   - **指定首次提交验收（提交后）**：

     ```powershell
     python tools\\review_gate.py --check first-commit --repo "<报告中的实际工作区>" --commit <40 位首次提交 SHA> --baseline baseline\\source-baseline.json --out ..\\agenttransfer-accept\\first-commit.json
     ```

     先做首次提交，再把 SHA 填进页面或命令。它要求单父、父提交=基线、改动只在 `app/`、`tests/`、`README.md`、`docs/`，且该提交中的冻结测试与数据未变；随后用 `git archive` 建独立干净副本并实跑测试。看到 `REVIEW GATE PASS (first-commit)` 才算通过。
   - Windows 上建议用 `git -c core.autocrlf=false clone ...` 做普通克隆复跑；即使检出为 CRLF，验收门也会按 LF 归一化后比对，并在该项标记 `(EOL normalized)`。验收输出写到包目录外，保持交付件只读。

## 硬约束

- 冻结测试 `tests/test_booking_limits.py`、`tests/test_booking_conflict.py` 只读；允许“接手前失败、接手后通过”，不允许改字节。
- 不改 `data/reservations.json`，不改 `create_reservation(instrument_id, user, start, duration_minutes)` 的签名和默认值。
- 只改 `app/`、`tests/`、`README.md`、`docs/`。周末预约规则仍未决，不要自行推断。

## 环境

- Windows 10/11，Python 3.10+（本包在 3.13 验证），Git 2.x。
- 不需要 `pip install`；`jsonschema` 可选，缺失时使用包内 `mini_schema`。
- 不需要联网；页面从 `file://` 打开即可。

## 当前限制

- 这是免安装的**离线 HTML + 本地 CLI** 桌面件，Tauri/Electron 原生壳尚未构建。
- 浏览器验包是轻校验；权威校验与恢复以 `inspect` / `apply` 为准。
- 异机、真人接手尚未实测；同机子会话只作为体验与卡点证据。请把实际用时、首次卡点、环境帮助和是否需要业务解释记录到 `AgentTransfer.html` 的“验收与记录”，或直接写进 `验收步骤.md` 的记录表。
"""


def acceptance_doc(meta: dict) -> str:
    bundle = meta["bundle"]
    baseline = meta["baseline"]
    return f"""# 验收步骤与记录表

> 对应包：`{PACKAGE_NAME}.zip` · 交接包 SHA-256：`{bundle['sha256']}`
> 基线：`{baseline['short_head']}` · 根提交：`{baseline['root_commit']}`
> 参考首次提交（第二阶段样本）：`{meta['reference_takeover']['commit']}`

## 0. 校验下载件

```powershell
Get-FileHash .\\{PACKAGE_NAME}.zip -Algorithm SHA256
```

与发布页或 `dist/phase5/package-info.json` 里的 `zip.sha256` 对比。解压后进入 `{PACKAGE_NAME}` 文件夹，双击 `AgentTransfer.html`，不要只把 HTML 单独拷走。

## 1. 环境与包

```powershell
python tools\\doctor.py
```

预期最后一行：`ENV OK`。它检查 Python、Git、关键文件、`SHA256SUMS.txt`、交接包摘要和只读验包。

## 2. 只读验包

```powershell
python tools\\agenttransfer.py inspect handoff.agenttransfer
```

预期：`BUNDLE OK（只读）`；`sha256` 等于 `{bundle['sha256']}`；`handoff_id` 为 `{bundle['handoff_id']}`；`snapshot` 为 `{bundle['snapshot_fingerprint']}`；`frozen` 列出两个测试。

## 3. 准备 B 的仓库

已有仓库：

```powershell
git -C "<B 仓库>" rev-parse HEAD
git -C "<B 仓库>" log --format=%H --reverse
git -C "<B 仓库>" status --porcelain
```

预期 HEAD `{baseline['head']}`，第一条历史 `{baseline['root_commit']}`。把 status 输出保存下来，apply 后要完全一致。

> Windows 的 `core.autocrlf` 可能让首次 `git status` 把文本文件显示为修改；不要 `git reset`，也不要手工还原。工具按根提交与基线判身份，B 原目录不做任何写入。

没有仓库时，用包内基线新建：

```powershell
git clone baseline\\agenttransfer-lab-booking.bundle "<B 仓库>"
```

## 4. 隔离恢复

```powershell
python tools\\agenttransfer.py apply handoff.agenttransfer --repo "<B 仓库>" --workspace-root "<仓库外目录>"
```

预期：

- `identity verified (root match: True , baseline present: True )`
- `scene worktree → <...>` 或 `APPLY OK（已有接手进度）`
- `layer staged → pass (2 files)`、`unstaged → pass (3 files)`、`untracked → pass (4 files)`
- `B original unchanged`
- 输出实际 `workspace`、`materials` 与 `instructions.md` 路径
- 生成 `receive-report.json`；把这份报告读回页面，后续命令都使用其中的实际路径

失败时工具只会清理“本次调用创建、且仍在 worktree 注册表中”的隔离工作区；已有目录、已有文件、暂存区和提交不会被删除或重置。B 原目录应保持原样。保留 `receive-report.json` 和终端输出。

### 重复 apply 与已有接手进度

只要目标目录在调用开始前已经存在，工具先核对归属，不会直接重建：

| 目标目录状态 | 工具行为 |
| --- | --- |
| 不存在 | 新建隔离工作区；失败时只清理本次创建的内容。 |
| 已存在，报告、包摘要、仓库身份、worktree 注册都能核实 | 原样保留，返回报告里的实际继续路径；首次报告保存为 `receive-report.first.json`。 |
| 已存在，但报告缺失 / 包摘要不同 / 路径不一致 / 未注册 | 停止并显示已有目录；不改文件、不改 Git 状态、不重置提交。 |

如果报告显示 `repeat: true`，页面会标出“已有接手进度”，并列出领先基线的提交数、暂存/未暂存/未跟踪数量。继续用原工作区，不要 reset，也不要再次 apply。归属确认不了时，换一个新的 `--workspace-root` 做全新恢复，不要复用旧目录。

## 5. TRAE 接手

用 TRAE 打开 `receive-report.json` 里的 `next.open_directory`，在新会话粘贴页面“复制接手指令”（或报告里的 `next.instruction_file`）。worktree 是 detached HEAD，直接提交即可；如需分支，先 `git switch -c takeover`。接手前 A 的现状是 11 个测试 2 失败，第 6 步的 OK 是完成目标，不是起点。先只读核对：

1. 当前任务、已完成/剩余；
2. 规则 R-001～R-013 中当前有效、已被取代、已放弃、待确认的边界；
3. Git 现场：暂存 2、未暂存 3、选中新文件 4；
4. 冻结测试与不得改动项。

然后只在允许范围完成剩余实现。参考实现方向：同一仪器、状态为 pending/approved 的预约区间重叠时拒绝；首尾相接允许；拒绝时不写入记录。

## 6. 测试与首次提交

在报告给出的实际工作区目录：

```powershell
python -m unittest discover -s tests -q
git status --porcelain
```

预期 `Ran 11 tests`、`OK`、退出码 0。然后做一次工作区检查（提交前也可以）：

```powershell
python tools\\review_gate.py --check workspace --repo "<实际工作区>" --baseline baseline\\source-baseline.json --out ..\\agenttransfer-accept\\workspace-check.json
```

预期 `REVIEW GATE PASS (workspace)`；报告里的 `head_at_check` 是检查时 HEAD，`dirty` 表示当时是否有未提交改动。工作区检查通过不等于首次提交验收通过。

再创建首次提交：

```powershell
git add -A
git commit -m "feat: 完成同一仪器预约冲突校验"
git rev-parse HEAD
```

记录 40 位 SHA；首次提交的父节点必须是 `{baseline['short_head']}`。

## 7. 指定首次提交验收

```powershell
python tools\\review_gate.py --check first-commit --repo "<实际工作区>" --commit <40 位首次提交 SHA> --baseline baseline\\source-baseline.json --out ..\\agenttransfer-accept\\first-commit.json
```

预期 `REVIEW GATE PASS (first-commit)`。它会核对：

- 提交存在，且恰好有一个父提交（合并提交、根提交直接拒绝）；
- 父提交等于基线 `{baseline['head']}`；
- 改动路径只在 `app/`、`tests/`、`README.md`、`docs/`；
- 该提交中的冻结测试与 `data/reservations.json` 逐字节等于 A 基线；
- 用 `git archive` 从该提交导出独立干净副本，在副本里实际运行全量测试。

报告包含 `check_type`、`tested_sha`、`expected_parent`、`actual_parents`、`changed_paths`、冻结文件核对、实际测试命令与退出码。超时、未执行或无法确认时会如实写 `tests: timeout` / `not_run`，不会当作通过。输出写到包目录外；不要把验收结果写进交付包。

## 8. 独立复跑

把首次提交克隆到包外的新目录，再跑一次工作区检查：

```powershell
git -c core.autocrlf=false clone "<实际工作区>" "<独立复跑目录>"
git -C "<独立复跑目录>" checkout <首次提交 SHA>
python tools\\review_gate.py --check workspace --repo "<独立复跑目录>" --baseline baseline\\source-baseline.json --out ..\\agenttransfer-accept\\rerun.json
```

预期再次 `REVIEW GATE PASS (workspace)`，且 `head_at_check` 等于首次提交 SHA。验收门能识别纯 CRLF 检出，并在对应项标记 `(EOL normalized)`；如果仍失败，说明文件内容真的变了，不要改测试或数据来绕过。

> `first-commit` 模式本身已经会用 `git archive` 建独立副本并实跑测试；这里的普通克隆复跑是额外一层，证明提交离开接手工作区也能通过。

## 9. 核对 B 的原目录

```powershell
git -C "<B 仓库>" status --porcelain
```

与第 3 步保存的输出逐行一致；`receive-report.json` 的 `scene.b_original_unchanged` 应为 `true`。

## 10. 记录表

| 项 | 实测值 |
| --- | --- |
| 接手人 / 是否参与开发 |  |
| 机器 / 系统 / Python / Git / TRAE 版本 |  |
| 开始时间 |  |
| 结束时间 |  |
| 总用时 |  |
| 首次卡点 |  |
| 环境帮助（安装、路径、权限） |  |
| 业务解释（规则、历史数据、周末） |  |
| 是否需要人工改代码 |  |
| 工作区检查结果（head_at_check / dirty） |  |
| 首次提交 SHA |  |
| 首次提交验收结果（父提交 / 范围 / 冻结文件 / 测试） |  |
| 测试命令 / 退出码 / 结果 |  |
| 独立复跑结果 |  |
| B 原目录是否未变 |  |
| 结论（待实测 / 通过 / 未通过） |  |

## 常见卡点

| 现象 | 下一步 |
| --- | --- |
| `python` 不是命令 | 安装 Python 3.10+ 并勾选 Add to PATH，或改用 `py -3` |
| `git` 不是命令 | 安装 Git for Windows，重开终端 |
| 包摘要不一致 | 不要 apply；重新下载，或用 `Get-FileHash` 对比发布页 |
| `git status` 出现大量 M（换行转换） | 不要 reset；记录 apply 前后是否一致，身份仍按根提交/基线核对 |
| 独立复跑 `review_gate` 哈希失败 | 先看是否 CRLF：用 `git -c core.autocrlf=false clone` 重克隆；验收门会把纯 CRLF 标为 `(EOL normalized)` |
| 终端出现红字 `NativeCommandError` | Git 把进度写到 stderr；命令退出码为 0 时通常不是失败，继续看最后的 `REVIEW GATE PASS` |
| `APPLY REFUSED：仓库身份不匹配` | 选错仓库；用根提交 `{baseline['root_commit']}` 核对 |
| `APPLY BLOCKED：缺少源基线提交` | 先 `git fetch` 或从 `baseline/` 的 bundle 获取基线 |
| `worktree` 已存在且报告能核实 | 工具会原样保留并返回实际继续路径；不要删目录，不要 reset。 |
| `worktree` 已存在但报告缺失 / 包摘要不同 | 工具会停止并保留目录；人工确认归属，或换一个仓库外的 `--workspace-root` 做全新恢复。 |
| 重复 apply 后看到“已有接手进度” | 这是保护生效：暂存、未暂存、未跟踪和提交都被保留；继续用该工作区。 |
| 浏览器不能解压 ZIP | 用 `inspect`；页面仍可查看接手卡 |
| 粘贴板被浏览器拦截 | 用 `materials/instructions.md` 原文复制 |
| 测试仍 2 项失败 | 冲突校验未覆盖 approved 历史记录；不要改测试 |
| 121 分钟或历史数据测试失败 | 默认值/数据文件被改；恢复后重跑，不要放宽测试 |

## 结论口径

- 异机、真人结果未出时，结论写“待实测”，不要用同机子会话代替。
- 本包内页面与 CLI 的成功只证明交付件可用，不证明第三方已独立完成接手。
"""


def readme_txt() -> str:
    return f"""AgentTransfer {PACKAGE_VERSION} 桌面接手件（样例）
1. AgentTransfer.html        双击打开：验包、读取 receive-report.json、接手卡、两段验收命令、记录
2. 接手说明.md               六步上手（含重复 apply 保护）
3. 验收步骤.md               工作区检查 / 指定首次提交验收 / 独立复跑
4. handoff.agenttransfer     实际交接包
5. baseline/                 源码基线（git bundle + 源码快照 + 冻结哈希）
6. tools/                    接收 CLI、验收门、环境检查
7. schema/                   v0 Schema
8. materials/                可读接手卡与证据原文
9. 检查环境.cmd              双击运行 doctor.py
10. SHA256SUMS.txt           包内文件摘要

apply 成功后，把生成的 receive-report.json 读回页面；页面使用报告里的实际
工作区、材料和验收路径，不按目录名猜测。目标目录已存在时会先核对归属：
能核实就保留并返回继续路径，不能核实就停止，不删除文件、不重置提交。

离线可用；不修改 B 的原仓库。样例数据，不用于生产。
"""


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


def cmd_launcher() -> str:
    return (
        "@echo off\r\n"
        "chcp 65001 >nul\r\n"
        'start "" "%~dp0AgentTransfer.html"\r\n'
    )


def cmd_doctor() -> str:
    return (
        "@echo off\r\n"
        "chcp 65001 >nul\r\n"
        'cd /d "%~dp0"\r\n'
        "echo AgentTransfer 环境与交付件检查\r\n"
        "python tools\\doctor.py\r\n"
        "echo.\r\n"
        "pause\r\n"
    )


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
    # Re-read the temporary archive before publishing it. Every entry must
    # live under the single top-level folder and match the staged bytes.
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
    for required in (BUNDLE, HANDOFF, ROUTE, BASELINE, RECEIVE, APP_TEMPLATE, APP_CSS, APP_JS):
        if not required.exists():
            raise SystemExit(f"缺少输入: {required}")

    bundle_data = read_bundle(BUNDLE)
    handoff = bundle_data["handoff"]
    manifest = bundle_data["manifest"]
    route = load(ROUTE)
    baseline_raw = load(BASELINE)
    receive = load(RECEIVE)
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
        "source_repo": "sample/lab-booking（A 的原始检出；未随包分发）",
    }
    reference = route.get("takeover", {}).get("first_commit", {})
    meta = {
        "package_version": PACKAGE_VERSION,
        "built_at": built_at,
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
            "commit": reference.get("sha", "f086ffc484343707c33dab73f43ed2b49564a3b2"),
            "subject": reference.get("subject", "feat: 完成同一仪器预约冲突校验"),
            "tests_before": "11 tests / 2 failures",
            "tests_after": "11 tests / OK",
            "receive_decision": "worktree",
            "b_original_unchanged": True,
        },
        "limitations": [
            "离线 HTML + 本地 CLI 桌面件；Tauri/Electron 原生壳未构建。",
            "异机、真人接手尚未实测；同机子会话只作体验证据。",
            "浏览器验包为轻校验；权威校验以 inspect/apply 为准。",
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
        "4. apply 成功后把 receive-report.json 读回 AgentTransfer.html；接手指令用报告里的实际路径。\n"
        "5. handoff.md 的“验证”是完成后目标；接手前 A 为 11 tests / 2 failures（见 evidence/a-initial-failure.txt）。\n",
    )

    # 2) Source baseline.
    base = STAGING / "baseline"
    base.mkdir()
    git("bundle", "create", str(base / "agenttransfer-lab-booking.bundle"), "--all", cwd=A_REPO)
    git(
        "archive",
        "--format=zip",
        f"--output={base / 'source-baseline.zip'}",
        baseline["head"],
        cwd=A_REPO,
    )
    write(base / "source-baseline.json", dump(baseline))
    write(base / "README.txt", baseline_readme())

    # 3) Evidence copies.
    evidence = STAGING / "evidence"
    copy(INITIAL_FAILURE, evidence / "a-initial-failure.txt")
    copy(ROUTE, evidence / "route-codex-to-trae.json")
    copy(RECEIVE, evidence / "receive-report-phase2.json")
    copy(HANDOFF, evidence / "handoff.json")
    write(evidence / "README.txt", "源工程证据副本：A 的初始失败、Codex → TRAE 路线记录、第二阶段首次接收报告。\n")

    # 4) Receiver CLI and schemas.
    for name in ("agenttransfer.py", "at_common.py", "mini_schema.py", "review_gate.py", "env_check.py", "missing_view.py", "doctor.py"):
        copy(ROOT / "tools" / name, STAGING / "tools" / name)
    for name in ("handoff.v0.schema.json", "bundle.v0.schema.json"):
        copy(ROOT / "schema" / name, STAGING / "schema" / name)

    # 5) Documents and launchers.
    write(STAGING / "接手说明.md", one_page_guide(meta))
    write(STAGING / "验收步骤.md", acceptance_doc(meta))
    write(STAGING / "README.txt", readme_txt())
    write(STAGING / "启动接手.cmd", cmd_launcher())
    write(STAGING / "检查环境.cmd", cmd_doctor())
    write(STAGING / "AgentTransfer.html", build_html(meta, handoff))

    # 6) Package manifest (does not list itself or SHA256SUMS).
    files = []
    for path in sorted(STAGING.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(STAGING).as_posix()
        if rel in ("package-manifest.json", "SHA256SUMS.txt"):
            continue
        files.append({"path": rel, "bytes": path.stat().st_size, "sha256": sha256_file(path)})
    package_manifest = {
        "package_version": PACKAGE_VERSION,
        "built_at": built_at,
        "route": {"route_id": route["route_id"], "label": "Codex → TRAE"},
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
            "桌面件为离线 HTML + 本地 CLI，不是原生安装包。",
        ],
    }
    write(STAGING / "package-manifest.json", dump(package_manifest))

    # 7) SHA256SUMS over every file except itself.
    lines = []
    for path in sorted(STAGING.rglob("*")):
        if not path.is_file() or path.name == "SHA256SUMS.txt":
            continue
        rel = path.relative_to(STAGING).as_posix()
        lines.append(f"{sha256_file(path)}  {rel}")
    write(STAGING / "SHA256SUMS.txt", "\n".join(lines) + "\n")

    # 8) Publish the zip atomically, then record its digest outside the package.
    write_zip([path for path in STAGING.rglob("*") if path.is_file()])
    zip_sha = sha256_file(ZIP_PATH)
    write(
        ZIP_PATH.with_name(ZIP_PATH.name + ".sha256"),
        f"{zip_sha}  {ZIP_PATH.name}\n",
    )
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
        "files": files,
        "acceptance_expected": {
            "first_commit_parent": baseline["head"],
            "tests": "11 tests / OK / exit 0",
            "review_gate": "pass",
            "b_original_unchanged": True,
            "frozen_tests_unchanged": True,
        },
    }
    PHASE5.mkdir(parents=True, exist_ok=True)
    write(PHASE5 / "package-info.json", dump(info))

    print("PACKAGE OK")
    print("folder ", STAGING)
    print("zip    ", ZIP_PATH)
    print("bytes  ", info["zip"]["bytes"])
    print("sha256 ", info["zip"]["sha256"])
    print("bundle ", meta["bundle"]["sha256"])
    print("files  ", len(files))
    print("info   ", PHASE5 / "package-info.json")


if __name__ == "__main__":
    main()
