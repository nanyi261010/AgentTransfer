"""Phase-9 enhancement S8 tests: host flag + page confirmation for Git snapshots."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
sys.path.insert(0, str(TOOLS))

import passport as passport_cli  # noqa: E402
from test_phase9_passport_s3 import THREAD_ID, create_codex_fixture  # noqa: E402
from test_phase9_passport_s7 import HOST_JS, INDEX, HostProcess  # noqa: E402
from test_phase9_passport_s9_overlay import (  # noqa: E402
    add_git_identity,
    write_overlay,
)
from test_phase9_passport_s10_capture_git import REMOTE, git  # noqa: E402
from test_phase9_passport_s12_attach_snapshot import (  # noqa: E402
    add_dirty_layers,
    advance_head,
    build_clean_repo,
)


def make_mismatch_passport(base: Path) -> tuple[Path, Path, str, str]:
    home = create_codex_fixture(base)
    repo = base / "repo"
    session_head = build_clean_repo(repo)
    current_head = advance_head(repo)
    add_dirty_layers(repo)
    overlay = write_overlay(
        base,
        remote_normalized="github.com/example/lab-booking",
        root_commit_sha=session_head,
    )
    add_git_identity(home, session_head, REMOTE)
    passport = base / "codex.passport"
    passport_cli.detach_codex(
        THREAD_ID,
        passport,
        repo=str(repo),
        codex_home=home,
        handoff=overlay,
        capture_git=True,
    )
    return passport, repo, session_head, current_head


def make_clean_passport(base: Path) -> tuple[Path, Path, str]:
    home = create_codex_fixture(base)
    repo = base / "repo"
    head = build_clean_repo(repo)
    overlay = write_overlay(
        base,
        remote_normalized="github.com/example/lab-booking",
        root_commit_sha=head,
    )
    add_git_identity(home, head, REMOTE)
    passport = base / "codex.passport"
    passport_cli.detach_codex(
        THREAD_ID,
        passport,
        repo=str(repo),
        codex_home=home,
        handoff=overlay,
        capture_git=True,
    )
    return passport, repo, head


NODE_HARNESS = r"""
const fs = require("fs");
const src = fs.readFileSync(process.argv[2], "utf8");
const scenario = process.argv[3];
const marker = "async function runPassportAttach()";
const start = src.indexOf(marker);
if (start < 0) throw new Error("runPassportAttach not found");
let depth = 0;
let end = -1;
for (let j = src.indexOf("{", start); j < src.length; j += 1) {
  if (src[j] === "{") depth += 1;
  else if (src[j] === "}") {
    depth -= 1;
    if (depth === 0) { end = j + 1; break; }
  }
}
const fnSrc = src.slice(start, end);
const store = { errors: [], pills: [], toasts: [], rendered: [] };
const els = {};
function el(id) {
  if (!els[id]) els[id] = { value: "", checked: false, hidden: true, disabled: false, textContent: "" };
  return els[id];
}
el("passport-target").value = "trae_workspace";
el("passport-repo").value = "C:\\repo";
el("passport-root").value = "C:\\workspaces";
const S = { busy: false, passportInspect: { ok: true }, passportAttach: null };
const calls = [];
const report = {
  target: "trae_workspace", agent_id: "agent-1", attach_id: "attach-1",
  native_session: false, workspace_only: true, same_model: false,
  identity_continuity: "workspace_only", snapshot_origin: "current_repo_snapshot",
  applied: "current_repo_snapshot", applied_base: "current_head", dirty_layers: [],
  warnings: [], workspace: "C:\\ws", materials: "C:\\m", report_path: "C:\\r.json",
};
const api = async (action, body) => {
  calls.push({ action, body: JSON.parse(JSON.stringify(body || {})) });
  if (action === "passport/attach") {
    const nth = calls.filter((item) => item.action === "passport/attach").length;
    if (scenario === "other-error") {
      const err = new Error("后端崩了"); err.code = "internal_error"; throw err;
    }
    if (nth === 1) {
      const err = new Error("snapshot"); err.code = "git_snapshot_requires_accept"; throw err;
    }
    return report;
  }
  if (action === "dialog/confirm") {
    if (scenario === "cancel-throw") {
      const err = new Error("已取消选择。"); err.code = "cancelled"; throw err;
    }
    if (scenario === "cancel-false") return { confirmed: false };
    if (scenario === "accept") return { confirmed: true };
    const err = new Error("对话框失败"); err.code = "dialog_failed"; throw err;
  }
  throw new Error("unexpected action: " + action);
};
const factory = new Function(
  "$", "S", "withBusy", "api", "showError", "hideError", "setPill",
  "renderPassportAttach", "toast",
  fnSrc + "\nreturn runPassportAttach;",
);
const run = factory(
  el, S, async (message, fn) => fn(), api,
  (node, message) => { store.errors.push(message); node.textContent = message; },
  (node) => { node.hidden = true; },
  (node, cls, label) => { store.pills.push([cls, label]); },
  (data) => { store.rendered.push(data); },
  (message) => { store.toasts.push(message); },
);
run().then(() => {
  console.log(JSON.stringify({
    scenario, calls, store,
    attached: S.passportAttach,
    buttonDisabled: el("btn-passport-attach").disabled,
  }));
}).catch((error) => {
  console.log(JSON.stringify({ scenario, uncaught: error.message }));
  process.exitCode = 1;
});
"""


class HostPageAttachLogicTests(unittest.TestCase):
    """Behaviour of runPassportAttach when the confirm dialog is cancelled."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.node = shutil.which("node")
        if not cls.node:
            raise unittest.SkipTest("node is not available")
        cls.temp = Path(tempfile.mkdtemp(prefix="agent-passport-s8-js-"))
        cls.harness = cls.temp / "harness.cjs"
        cls.harness.write_text(NODE_HARNESS, encoding="utf-8")

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.temp, ignore_errors=True)

    def run_scenario(self, scenario: str) -> dict:
        proc = subprocess.run(
            [self.node, str(self.harness), str(HOST_JS), scenario],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout.strip().splitlines()[-1])

    def assert_cancelled(self, result: dict) -> None:
        self.assertEqual(
            result["store"]["errors"],
            ["已取消：未按当前快照恢复，未生成 attach。"],
        )
        self.assertEqual(result["store"]["pills"], [["warn", "已取消"]])
        self.assertEqual(result["store"]["rendered"], [])
        self.assertEqual(result["store"]["toasts"], [])
        self.assertIsNone(result["attached"])
        self.assertFalse(result["buttonDisabled"])
        attach_calls = [
            item for item in result["calls"] if item["action"] == "passport/attach"
        ]
        self.assertEqual(len(attach_calls), 1, result["calls"])
        self.assertNotIn("accept_git_snapshot", attach_calls[0]["body"])

    def test_01_dialog_cancelled_shows_cancelled(self) -> None:
        result = self.run_scenario("cancel-throw")
        self.assert_cancelled(result)
        self.assertEqual(
            [item["action"] for item in result["calls"]],
            ["passport/attach", "dialog/confirm"],
        )

    def test_02_confirmed_false_shows_cancelled(self) -> None:
        result = self.run_scenario("cancel-false")
        self.assert_cancelled(result)

    def test_03_confirmed_true_retries_once_with_flag(self) -> None:
        result = self.run_scenario("accept")
        attach_calls = [
            item for item in result["calls"] if item["action"] == "passport/attach"
        ]
        self.assertEqual(len(attach_calls), 2)
        self.assertTrue(attach_calls[1]["body"]["accept_git_snapshot"])
        self.assertEqual(len(result["store"]["rendered"]), 1)
        self.assertEqual(result["store"]["errors"], [])
        self.assertEqual(result["store"]["pills"], [])
        self.assertEqual(result["store"]["toasts"], ["已接上 Agent（trae_workspace）"])
        self.assertIsNotNone(result["attached"])
        self.assertFalse(result["buttonDisabled"])

    def test_04_other_dialog_error_goes_to_outer_catch(self) -> None:
        result = self.run_scenario("dialog-failed")
        self.assertEqual(result["store"]["errors"], ["对话框失败"])
        self.assertEqual(result["store"]["pills"], [["bad", "接上失败"]])
        self.assertEqual(result["store"]["rendered"], [])
        self.assertFalse(result["buttonDisabled"])


class HostAcceptSnapshotTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.temp = Path(tempfile.mkdtemp(prefix="agent-passport-s8-"))
        mismatch_base = cls.temp / "mismatch"
        mismatch_base.mkdir()
        cls.passport, cls.repo, cls.session_head, cls.current_head = (
            make_mismatch_passport(mismatch_base)
        )
        cls.host = HostProcess(cls.temp / "runtime")

    @classmethod
    def tearDownClass(cls) -> None:
        cls.host.stop()
        shutil.rmtree(cls.temp, ignore_errors=True)

    def open_passport(self, path: Path | None = None) -> dict:
        payload = self.host.call(
            "passport/open", {"path": str(path or self.passport)}
        )
        self.assertTrue(payload["ok"], payload)
        return payload["data"]

    def workspace_root(self, name: str) -> Path:
        return self.temp / "workspaces" / name

    def test_01_attach_without_flag_requires_accept(self) -> None:
        self.open_passport()
        root = self.workspace_root("no-flag")
        payload = self.host.call(
            "passport/attach",
            {
                "target": "trae_workspace",
                "repo": str(self.repo),
                "workspace_root": str(root),
                "open": False,
            },
        )
        self.assertFalse(payload["ok"], payload)
        self.assertEqual(
            payload["error"]["code"], "git_snapshot_requires_accept"
        )
        self.assertFalse(root.exists())

    def test_02_attach_with_flag_reports_accepted_snapshot(self) -> None:
        self.open_passport()
        root = self.workspace_root("accepted")
        payload = self.host.call(
            "passport/attach",
            {
                "target": "trae_workspace",
                "repo": str(self.repo),
                "workspace_root": str(root),
                "open": False,
                "accept_git_snapshot": True,
            },
        )
        self.assertTrue(payload["ok"], payload)
        report = payload["data"]
        self.assertTrue(report["git"]["accepted_snapshot"])
        self.assertEqual(report["applied_base"], "current_head")
        self.assertEqual(report["applied"], "current_repo_snapshot")
        self.assertFalse(report["historical_match"])
        self.assertEqual(report["snapshot_origin"], "current_repo_snapshot")
        workspace = Path(report["workspace"])
        self.assertEqual(git(workspace, "rev-parse", "HEAD"), self.current_head)

        state = self.host.call("passport/state", {})
        self.assertEqual(state["data"]["attach"]["applied_base"], "current_head")

    def test_03_rejects_non_boolean_flag(self) -> None:
        self.open_passport()
        for index, value in enumerate(("true", 1, None, [], {})):
            payload = self.host.call(
                "passport/attach",
                {
                    "target": "generic",
                    "out": str(self.temp / f"bad-flag-{index}"),
                    "accept_git_snapshot": value,
                },
            )
            self.assertFalse(payload["ok"], payload)
            self.assertEqual(payload["error"]["code"], "bad_request", value)

    def test_04_clean_snapshot_has_no_patch_application(self) -> None:
        clean_base = Path(tempfile.mkdtemp(dir=self.temp, prefix="clean-"))
        passport, repo, head = make_clean_passport(clean_base)
        self.open_passport(passport)
        payload = self.host.call(
            "passport/attach",
            {
                "target": "trae_workspace",
                "repo": str(repo),
                "workspace_root": str(clean_base / "workspaces"),
                "open": False,
            },
        )
        self.assertTrue(payload["ok"], payload)
        report = payload["data"]
        self.assertEqual(report["applied"], "clean_snapshot")
        self.assertEqual(report["dirty_layers"], [])
        self.assertEqual(report["applied_base"], "current_head")
        self.assertTrue(report["runtime_git_applied"])
        self.assertEqual(git(Path(report["workspace"]), "rev-parse", "HEAD"), head)

    def test_05_page_confirm_and_render_copy(self) -> None:
        script = HOST_JS.read_text(encoding="utf-8")
        self.assertIn('error.code === "git_snapshot_requires_accept"', script)
        self.assertIn(
            "当前仓库 HEAD 与会话不一致，是否按当前快照恢复？", script
        )
        self.assertIn('api("dialog/confirm"', script)
        self.assertIn("body.accept_git_snapshot = true", script)
        cancel_block = script.split("if (!answer.confirmed) {", 1)[1].split(
            "return;", 1
        )[0]
        self.assertIn("未按当前快照恢复", cancel_block)
        self.assertNotIn("passport/attach", cancel_block)

        for text in (
            "当前仓库快照（干净），未应用补丁",
            "快照补丁已应用（基线 current_head）",
            "已按确认应用；HEAD 与会话不一致",
            "未恢复快照，工作区为基线",
            "legacy Git 现场已恢复",
        ):
            self.assertIn(text, script)
        for text in ("工作区已完整恢复", "完整转移"):
            self.assertNotIn(text, script)
            self.assertNotIn(text, INDEX.read_text(encoding="utf-8"))
        self.assertIn('rows.push(["runtime Git", gitSnapshotText(report)])', script)

        cancel_index = script.index("if (!answer.confirmed)")
        accept_index = script.index("body.accept_git_snapshot = true")
        assign_index = script.index("S.passportAttach = data;")
        self.assertLess(cancel_index, accept_index)
        self.assertLess(accept_index, assign_index)


if __name__ == "__main__":
    unittest.main()
