/* Real-browser check for the phase-5 offline takeover page.
 *
 * Opens AgentTransfer.html from file://, verifies the real bundle, then loads:
 *   - a mismatched receive-report.json      -> mismatch state
 *   - the first (non-repeat) receive report -> new worktree state
 *   - a synthetic existing-mode report      -> existing state
 *   - a report with marker paths            -> proves commands come from the report
 *   - the real repeat receive report        -> "已有接手进度" + actual paths
 * Finally fills the first-commit SHA and captures both acceptance commands.
 *
 * Usage:
 *   node tools/phase5_browser_check.mjs ^
 *     --html dist/phase5/drill/extracted/AgentTransfer-0.4.1/AgentTransfer.html ^
 *     --bundle dist/phase5/drill/extracted/AgentTransfer-0.4.1/handoff.agenttransfer ^
 *     --first-report dist/phase5/drill/workspaces/.../receive-report.first.json ^
 *     --report dist/phase5/drill/workspaces/.../receive-report.json ^
 *     --existing-workspace dist/phase5/drill/repo/lab-booking-b ^
 *     --out dist/phase5/browser-check.json --shots .screenshots/phase5
 */
import { spawn } from "node:child_process";
import { mkdirSync, writeFileSync, rmSync, readFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { pathToFileURL } from "node:url";

const args = {};
for (let i = 2; i < process.argv.length; i += 2) {
  args[process.argv[i].replace(/^--/, "")] = process.argv[i + 1];
}
const html = path.resolve(args.html || "dist/phase5/drill/extracted/AgentTransfer-0.4.1/AgentTransfer.html");
const bundle = path.resolve(args.bundle || "dist/phase5/drill/extracted/AgentTransfer-0.4.1/handoff.agenttransfer");
const firstReport = path.resolve(args["first-report"] || "");
const report = path.resolve(args.report || "");
const existingWorkspace = path.resolve(args["existing-workspace"] || "");
const out = path.resolve(args.out || "dist/phase5/browser-check.json");
const shots = path.resolve(args.shots || ".screenshots/phase5");
mkdirSync(shots, { recursive: true });
mkdirSync(path.dirname(out), { recursive: true });

const CHROME = "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe";
const PORT = 9335;
const profile = path.join(tmpdir(), "at-phase5-chrome-" + process.pid);
const variants = path.join(tmpdir(), "at-phase5-reports-" + process.pid);
mkdirSync(variants, { recursive: true });
const writes = [];

function variant(name, mutate) {
  const data = JSON.parse(readFileSync(report, "utf-8"));
  mutate(data);
  const file = path.join(variants, name + ".json");
  writeFileSync(file, JSON.stringify(data, null, 2) + "\n", "utf-8");
  writes.push(file);
  return file;
}

const real = JSON.parse(readFileSync(report, "utf-8"));
const badReport = variant("bad-bundle", (data) => { data.bundle.sha256 = "0".repeat(64); });
const existingReport = variant("existing", (data) => {
  data.repeat = false;
  data.progress = null;
  data.scene.decision = "existing";
  data.scene.workspace = existingWorkspace;
  data.next.open_directory = existingWorkspace;
});
const markerReport = variant("marker-paths", (data) => {
  data.scene.workspace = "D:\\drill-marker\\actual-worktree";
  data.next.open_directory = "D:\\drill-marker\\actual-worktree";
  data.next.instruction_file = "D:\\drill-marker\\materials\\instructions.md";
  data.next.handoff_md = "D:\\drill-marker\\materials\\handoff.md";
  data.next.evidence_md = "D:\\drill-marker\\materials\\evidence.md";
  data.materials.path = "D:\\drill-marker\\materials";
});

class CDP {
  constructor(url) {
    this.ws = new WebSocket(url);
    this.id = 0;
    this.pending = new Map();
    this.events = [];
    this.ws.addEventListener("message", (event) => {
      const message = JSON.parse(event.data);
      if (message.id && this.pending.has(message.id)) {
        const { resolve, reject } = this.pending.get(message.id);
        this.pending.delete(message.id);
        if (message.error) reject(new Error(JSON.stringify(message.error)));
        else resolve(message.result);
      } else if (message.method) {
        this.events.push(message);
      }
    });
  }
  ready() {
    return new Promise((resolve, reject) => {
      if (this.ws.readyState === WebSocket.OPEN) return resolve();
      this.ws.addEventListener("open", resolve, { once: true });
      this.ws.addEventListener("error", reject, { once: true });
    });
  }
  send(method, params = {}) {
    const id = ++this.id;
    this.ws.send(JSON.stringify({ id, method, params }));
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      setTimeout(() => {
        if (this.pending.has(id)) {
          this.pending.delete(id);
          reject(new Error("CDP timeout: " + method));
        }
      }, 30000);
    });
  }
  close() {
    try { this.ws.close(); } catch (_) { /* ignore */ }
  }
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function evaluate(cdp, expression) {
  const result = await cdp.send("Runtime.evaluate", { expression, returnByValue: true, awaitPromise: true });
  if (result.exceptionDetails) throw new Error(result.exceptionDetails.text || "evaluate failed");
  return result.result.value;
}

async function waitFor(cdp, expression, timeout = 15000) {
  const started = Date.now();
  while (Date.now() - started < timeout) {
    if (await evaluate(cdp, expression)) return true;
    await sleep(200);
  }
  return false;
}

async function shot(cdp, name) {
  const result = await cdp.send("Page.captureScreenshot", { format: "png" });
  const file = path.join(shots, name + ".png");
  writeFileSync(file, Buffer.from(result.data, "base64"));
  return file;
}

async function setFile(cdp, selector, file) {
  const doc = await cdp.send("DOM.getDocument", { depth: -1 });
  const node = await cdp.send("DOM.querySelector", { nodeId: doc.root.nodeId, selector });
  if (!node.nodeId) throw new Error("找不到 " + selector);
  await cdp.send("DOM.setFileInputFiles", { nodeId: node.nodeId, files: [file] });
}

async function showReportCard(cdp) {
  await evaluate(cdp, "document.querySelector('[data-step=repo]').click()");
  await sleep(300);
  await evaluate(cdp, "document.querySelector('#report-card').scrollIntoView({block:'center'})");
  await sleep(300);
}

async function snapshot(cdp) {  return evaluate(cdp, `(() => ({
    status: document.querySelector('#status-pill').textContent,
    reportPill: document.querySelector('#report-pill').textContent,
    reportFacts: document.querySelector('#report-facts').innerText,
    reportNext: document.querySelector('#report-next').innerText,
    promptState: document.querySelector('#prompt-state').textContent,
    commands: document.querySelector('#command-list').innerText,
    prompt: document.querySelector('#prompt-text').value,
    workspaceCmd: document.querySelector('#workspace-check-command').textContent,
    firstCmd: document.querySelector('#first-commit-command').textContent,
    rerun: document.querySelector('#rerun-command').textContent,
  }))()`);
}

const assertions = [];
function expect(name, ok, detail) {
  assertions.push({ name, ok: !!ok, detail });
  if (!ok) console.error("ASSERT FAIL", name, detail);
}

async function main() {
  rmSync(profile, { recursive: true, force: true });
  const chrome = spawn(CHROME, [
    "--headless=new",
    `--remote-debugging-port=${PORT}`,
    `--user-data-dir=${profile}`,
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-gpu",
    "--allow-file-access-from-files",
    "--window-size=1440,1200",
    "about:blank",
  ], { stdio: "ignore" });

  let cdp;
  const jsErrors = [];
  try {
    let target = null;
    for (let i = 0; i < 60; i += 1) {
      try {
        const list = await (await fetch(`http://127.0.0.1:${PORT}/json/list`)).json();
        target = list.find((item) => item.type === "page");
        if (target) break;
      } catch (_) { /* not ready */ }
      await sleep(250);
    }
    if (!target) throw new Error("Chrome 调试端口未就绪");
    cdp = new CDP(target.webSocketDebuggerUrl);
    await cdp.ready();
    await cdp.send("Page.enable");
    await cdp.send("Runtime.enable");
    await cdp.send("DOM.enable");
    await cdp.send("Emulation.setDeviceMetricsOverride", { width: 1440, height: 1200, deviceScaleFactor: 1, mobile: false });

    await cdp.send("Page.navigate", { url: pathToFileURL(html).href });
    await sleep(1600);
    const initialShot = await shot(cdp, "01-archive-open");
    let state = await snapshot(cdp);
    expect("archive:status", state.status.includes("尚未验包"), state.status);
    expect("archive:report", state.reportPill.includes("未读取"), state.reportPill);
    expect("archive:prompt", state.prompt.includes("还没有读取 receive-report.json"), state.promptState);

    await setFile(cdp, "#bundle-file", bundle);
    const verified = await waitFor(cdp, "document.querySelector('#verify-pill') && document.querySelector('#verify-pill').textContent.includes('通过')", 20000);
    expect("bundle:verified", verified, "in-page bundle digest check");
    state = await snapshot(cdp);
    const preflightShot = await shot(cdp, "02-preflight");
    expect("preflight:status", state.status.includes("预检完成"), state.status);
    expect("preflight:commands", state.commands.includes("隔离恢复"), "apply command present");
    expect("preflight:no-accept", !state.commands.includes("工作区检查（可在提交前）"), "no report -> no accept commands");
    expect("preflight:prompt", state.prompt.includes("还没有读取 receive-report.json"), state.promptState);

    await setFile(cdp, "#report-file", badReport);
    await waitFor(cdp, "document.querySelector('#report-pill').textContent.includes('不一致')", 10000);
    state = await snapshot(cdp);
    await showReportCard(cdp);
    const mismatchShot = await shot(cdp, "03-report-mismatch");
    expect("mismatch:status", state.status.includes("报告不匹配"), state.status);
    expect("mismatch:pill", state.reportPill.includes("不一致"), state.reportPill);
    expect("mismatch:no-real-path", state.commands.includes("隔离恢复") && !state.commands.includes("工作区检查（可在提交前）"), state.commands.slice(0, 120));

    await setFile(cdp, "#report-file", firstReport);
    await waitFor(cdp, "document.querySelector('#report-pill').textContent.includes('已读取')", 10000);
    state = await snapshot(cdp);
    expect("first:status", state.status.includes("worktree"), state.status);
    expect("first:prompt-no-repeat", !state.prompt.includes("不要 reset"), state.promptState);
    expect("first:commands", state.commands.includes("工作区检查（可在提交前）") && state.commands.includes("指定首次提交验收（提交后）"), "both gates");
    await showReportCard(cdp);
    const firstShot = await shot(cdp, "04-new-worktree");

    await setFile(cdp, "#report-file", existingReport);
    await waitFor(cdp, "document.querySelector('#status-pill').textContent.includes('existing')", 10000);
    state = await snapshot(cdp);
    expect("existing:status", state.status.includes("existing"), state.status);
    expect("existing:workspace", state.reportFacts.includes(existingWorkspace), state.reportFacts.slice(0, 160));
    await showReportCard(cdp);
    const existingShot = await shot(cdp, "05-existing-mode");

    await setFile(cdp, "#report-file", markerReport);
    await waitFor(cdp, "document.querySelector('#command-list').innerText.includes('drill-marker')", 10000);
    state = await snapshot(cdp);
    expect("marker:command", state.commands.includes("D:\\drill-marker\\actual-worktree"), "commands follow report paths");
    expect("marker:prompt", state.prompt.includes("D:\\drill-marker\\materials\\instructions.md"), "prompt follows report paths");
    expect("marker:rerun", state.rerun.includes("drill-marker"), state.rerun.slice(0, 160));

    await setFile(cdp, "#report-file", report);
    await waitFor(cdp, "document.querySelector('#report-pill').textContent.includes('已读取')", 10000);
    await sleep(400);
    state = await snapshot(cdp);
    await showReportCard(cdp);
    const appliedShot = await shot(cdp, "06-existing-progress");
    const workspace = real.next.open_directory;
    expect("repeat:status", state.status.includes("已接收") && state.status.includes("worktree"), state.status);
    expect("repeat:progress", state.prompt.includes("已有接手进度") && state.prompt.includes("领先基线 1 个提交"), state.promptState);
    expect("repeat:facts", state.reportFacts.includes(workspace) && state.reportFacts.includes("已有接手进度"), state.reportFacts.slice(0, 200));
    expect("repeat:commands", state.commands.includes(workspace), "commands use actual workspace");
    expect("repeat:no-reset", state.reportNext.includes("不要再次 apply") && state.reportNext.includes("不要 reset"), state.reportNext.slice(0, 200));

    const commit = String(real.scene.head || "").trim();
    expect("repeat:commit-sha", /^[0-9a-f]{40}$/i.test(commit), commit);
    await evaluate(cdp, `(() => {
      const el = document.getElementById('rec-commit');
      el.value = ${JSON.stringify(commit)};
      el.dispatchEvent(new Event('input', { bubbles: true }));
      return true;
    })()`);
    await sleep(400);
    state = await snapshot(cdp);
    expect("gate:workspace-mode", state.workspaceCmd.includes("--check workspace") && state.workspaceCmd.includes("workspace-check.json"), state.workspaceCmd);
    expect("gate:first-commit-mode", state.firstCmd.includes("--check first-commit") && state.firstCmd.includes(commit), state.firstCmd);
    expect("gate:distinct", state.workspaceCmd !== state.firstCmd, "workspace check is not first-commit acceptance");
    expect("gate:rerun", state.rerun.includes(commit) && state.rerun.includes(workspace), state.rerun.slice(0, 220));

    await evaluate(cdp, "document.querySelector('[data-step=accept]').click()");
    await sleep(500);
    await evaluate(cdp, "document.querySelector('#workspace-check-command').scrollIntoView({block:'center'})");
    await sleep(300);
    const acceptShot = await shot(cdp, "07-two-gates");
    const acceptText = await evaluate(cdp, "document.querySelector('.panel.active').innerText");
    expect("accept:labels", acceptText.includes("工作区检查（可在提交前）") && acceptText.includes("指定首次提交验收（提交后）"), "two separate gates");
    expect("accept:checks", acceptText.includes("工作区检查通过") && acceptText.includes("指定首次提交验收通过"), "separate checklist items");

    const pageState = await evaluate(cdp, `(() => ({
      title: document.title,
      status: document.querySelector('#status-pill').textContent,
      verifyPill: document.querySelector('#verify-pill').textContent,
      rules: document.querySelectorAll('.rule').length,
      checks: document.querySelectorAll('.check-item').length,
      commands: document.querySelectorAll('.command-item').length,
      promptLen: document.getElementById('prompt-text').value.length,
      steps: [...document.querySelectorAll('.step')].map((b) => ({ step: b.dataset.step, done: b.classList.contains('done') })),
    }))()`);

    const passed = assertions.every((item) => item.ok);
    const result = {
      check_version: "agenttransfer.browser-check.v1",
      checked_at: new Date().toISOString(),
      mode: "same-machine-browser",
      html,
      bundle,
      reports: { first: firstReport, repeat: report, synthetic: [badReport, existingReport, markerReport] },
      title: await evaluate(cdp, "document.title"),
      verified,
      status_pill: pageState.status,
      page_state: pageState,
      assertions,
      passed,
      screenshots: {
        initial: initialShot,
        preflight: preflightShot,
        mismatch: mismatchShot,
        newWorktree: firstShot,
        existingMode: existingShot,
        existingProgress: appliedShot,
        acceptance: acceptShot,
      },
      applied_report: {
        handoff_id: real.handoff_id,
        decision: real.scene.decision,
        workspace,
        instruction_file: real.next.instruction_file,
        repeat: real.repeat,
        head: real.scene.head,
        commits_ahead: (real.progress || {}).commits_ahead,
      },
      terminal_note: "页面只读取用户选择的报告；文件存在性由 drill 中的 CLI 确认。",
      js_errors: jsErrors,
    };
    writeFileSync(out, JSON.stringify(result, null, 2) + "\n", "utf-8");
    console.log("BROWSER CHECK", passed ? "PASS" : "FAIL", "| assertions", assertions.length);
    console.log("screenshots", shots);
    console.log("out", out);
    if (!passed) process.exitCode = 1;
  } catch (error) {
    writeFileSync(out, JSON.stringify({
      check_version: "agenttransfer.browser-check.v1",
      checked_at: new Date().toISOString(),
      html,
      bundle,
      passed: false,
      error: String(error.stack || error),
      assertions,
      js_errors: jsErrors,
    }, null, 2) + "\n", "utf-8");
    console.error("BROWSER CHECK ERROR", error);
    process.exitCode = 1;
  } finally {
    if (cdp) {
      try {
        const events = cdp.events.filter((event) => event.method === "Runtime.exceptionThrown");
        for (const event of events) jsErrors.push(event.params.exceptionDetails.text);
      } catch (_) { /* ignore */ }
      cdp.close();
    }
    chrome.kill();
    await sleep(500);
    try { rmSync(profile, { recursive: true, force: true }); } catch (_) { /* ignore */ }
    try { rmSync(variants, { recursive: true, force: true }); } catch (_) { /* ignore */ }
  }
}

main();
