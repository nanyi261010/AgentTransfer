/* Real-browser check for the phase-4 offline takeover page.
 *
 * Launches headless Chrome, opens AgentTransfer.html from file://, sets the
 * real .agenttransfer file on the file input, waits for the in-page SHA/ZIP
 * verification, then walks the five steps and captures screenshots.
 *
 * Usage:
 *   node tools/phase4_browser_check.mjs ^
 *     --html dist/desktop/AgentTransfer-0.4.0/AgentTransfer.html ^
 *     --bundle dist/desktop/AgentTransfer-0.4.0/handoff.agenttransfer ^
 *     --out dist/phase4/browser-check.json ^
 *     --shots .screenshots/phase4
 */
import { spawn } from "node:child_process";
import { mkdirSync, writeFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { pathToFileURL } from "node:url";

const args = {};
for (let i = 2; i < process.argv.length; i += 2) {
  args[process.argv[i].replace(/^--/, "")] = process.argv[i + 1];
}
const html = path.resolve(args.html || "dist/desktop/AgentTransfer-0.4.0/AgentTransfer.html");
const bundle = path.resolve(args.bundle || "dist/desktop/AgentTransfer-0.4.0/handoff.agenttransfer");
const out = path.resolve(args.out || "dist/phase4/browser-check.json");
const shots = path.resolve(args.shots || ".screenshots/phase4");
mkdirSync(shots, { recursive: true });
mkdirSync(path.dirname(out), { recursive: true });

const CHROME = "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe";
const PORT = 9333;
const profile = path.join(tmpdir(), "at-phase4-chrome-" + process.pid);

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
    "--window-size=1440,1000",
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
    await cdp.send("Emulation.setDeviceMetricsOverride", { width: 1440, height: 1000, deviceScaleFactor: 1, mobile: false });

    await cdp.send("Page.navigate", { url: pathToFileURL(html).href });
    await sleep(1600);

    const title = await evaluate(cdp, "document.title");
    const initial = await shot(cdp, "01-verify-empty");

    const doc = await cdp.send("DOM.getDocument", { depth: -1 });
    const node = await cdp.send("DOM.querySelector", { nodeId: doc.root.nodeId, selector: "#bundle-file" });
    if (!node.nodeId) throw new Error("找不到 #bundle-file");
    await cdp.send("DOM.setFileInputFiles", { nodeId: node.nodeId, files: [bundle] });

    const verified = await waitFor(cdp, "document.querySelector('#verify-pill') && document.querySelector('#verify-pill').textContent.includes('通过')", 20000);
    await sleep(500);
    const verifyText = await evaluate(cdp, "document.querySelector('#verify-result').innerText");
    const verifyShots = await shot(cdp, "02-verify-result");
    const statusPill = await evaluate(cdp, "document.querySelector('#status-pill').textContent");

    // Card + a rule with evidence.
    await evaluate(cdp, "document.querySelector('[data-step=card]').click()");
    await sleep(500);
    const cardShot = await shot(cdp, "03-handoff-card");
    await evaluate(cdp, "document.querySelector('[data-rule=R-009]').click()");
    await evaluate(cdp, "document.querySelector('.rules-card').scrollIntoView({ block: 'start' })");
    await sleep(500);
    const evidenceShot = await shot(cdp, "04-evidence-r009");
    const evidenceText = await evaluate(cdp, "document.querySelector('#evidence-pane').innerText");

    // Repo commands with sample paths.
    await evaluate(cdp, "document.querySelector('[data-step=repo]').click()");
    await sleep(300);
    await evaluate(cdp, `(() => {
      const set = (id, value) => { const el = document.getElementById(id); el.value = value; el.dispatchEvent(new Event('input', { bubbles: true })); };
      set('repo-path', 'D:\\\\work\\\\lab-booking-b');
      set('ws-path', 'D:\\\\work\\\\agenttransfer-workspaces');
      return true;
    })()`);
    await sleep(300);
    const repoShot = await shot(cdp, "05-repo-commands");
    const commandText = await evaluate(cdp, "document.querySelector('#command-list').innerText");

    // TRAE prompt.
    await evaluate(cdp, "document.querySelector('[data-step=trae]').click()");
    await sleep(300);
    const traeShot = await shot(cdp, "06-trae-prompt");
    const prompt = await evaluate(cdp, "document.getElementById('prompt-text').value");

    // Acceptance + record.
    await evaluate(cdp, "document.querySelector('[data-step=accept]').click()");
    await sleep(300);
    await evaluate(cdp, `(() => {
      const set = (id, value) => { const el = document.getElementById(id); el.value = value; el.dispatchEvent(new Event('input', { bubbles: true })); };
      set('rec-start', '2026-11-29T16:20:00+08:00');
      set('rec-end', '2026-11-29T16:30:00+08:00');
      set('rec-blocker', '同机模拟：无真人');
      set('rec-result', 'pending');
      return true;
    })()`);
    await sleep(300);
    const acceptShot = await shot(cdp, "07-acceptance");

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

    const result = {
      check_version: "agenttransfer.browser-check.v0",
      checked_at: new Date().toISOString(),
      html,
      bundle,
      title,
      verified,
      status_pill: statusPill,
      page_state: pageState,
      screenshots: { initial, verifyShots, cardShot, evidenceShot, repoShot, traeShot, acceptShot },
      verify_text: verifyText,
      evidence_text_tail: evidenceText.slice(0, 800),
      command_text: commandText,
      prompt_head: prompt.slice(0, 600),
      js_errors: jsErrors,
    };
    writeFileSync(out, JSON.stringify(result, null, 2) + "\n", "utf-8");
    console.log("BROWSER CHECK", verified ? "PASS" : "FAIL");
    console.log("status", statusPill, "| rules", pageState.rules, "| checks", pageState.checks);
    console.log("screenshots", shots);
    console.log("out", out);
    if (!verified) process.exitCode = 1;
  } catch (error) {
    const result = {
      check_version: "agenttransfer.browser-check.v0",
      checked_at: new Date().toISOString(),
      html,
      bundle,
      verified: false,
      error: String(error.stack || error),
      js_errors: jsErrors,
    };
    writeFileSync(out, JSON.stringify(result, null, 2) + "\n", "utf-8");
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
  }
}

main();
