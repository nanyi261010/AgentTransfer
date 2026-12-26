/* Record a real browser session of the phase-4 offline takeover page.
 *
 * Captures the actual Chrome rendering at ~7 fps while walking the five
 * steps, then encodes the timed frames into MP4 with the bundled ffmpeg.
 *
 * Usage:
 *   node tools/phase4_record.mjs ^
 *     --html dist/desktop/AgentTransfer-0.4.0/AgentTransfer.html ^
 *     --bundle dist/desktop/AgentTransfer-0.4.0/handoff.agenttransfer ^
 *     --frames dist/phase4/video-frames ^
 *     --out dist/phase4/demo.mp4 ^
 *     --ffmpeg <ffmpeg.exe>
 */
import { spawn } from "node:child_process";
import { mkdirSync, writeFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const args = {};
for (let i = 2; i < process.argv.length; i += 2) {
  args[process.argv[i].replace(/^--/, "")] = process.argv[i + 1];
}
const html = path.resolve(args.html || "dist/desktop/AgentTransfer-0.4.0/AgentTransfer.html");
const bundle = path.resolve(args.bundle || "dist/desktop/AgentTransfer-0.4.0/handoff.agenttransfer");
const framesDir = path.resolve(args.frames || "dist/phase4/video-frames");
const out = path.resolve(args.out || "dist/phase4/demo.mp4");
const ffmpeg = args.ffmpeg || "ffmpeg";
rmSync(framesDir, { recursive: true, force: true });
mkdirSync(framesDir, { recursive: true });

const CHROME = "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe";
const PORT = 9334;
const profile = path.join(tmpdir(), "at-phase4-record-" + process.pid);
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

class CDP {
  constructor(url) {
    this.ws = new WebSocket(url);
    this.id = 0;
    this.pending = new Map();
    this.ws.addEventListener("message", (event) => {
      const message = JSON.parse(event.data);
      if (message.id && this.pending.has(message.id)) {
        const { resolve, reject } = this.pending.get(message.id);
        this.pending.delete(message.id);
        if (message.error) reject(new Error(JSON.stringify(message.error)));
        else resolve(message.result);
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
  close() { try { this.ws.close(); } catch (_) { /* ignore */ } }
}

async function evaluate(cdp, expression) {
  const result = await cdp.send("Runtime.evaluate", { expression, returnByValue: true, awaitPromise: true });
  if (result.exceptionDetails) throw new Error(result.exceptionDetails.text || "evaluate failed");
  return result.result.value;
}

async function waitFor(cdp, expression, timeout = 20000) {
  const started = Date.now();
  while (Date.now() - started < timeout) {
    if (await evaluate(cdp, expression)) return true;
    await sleep(200);
  }
  return false;
}

async function typeInto(cdp, selector, text, delay = 18) {
  await evaluate(cdp, `document.querySelector(${JSON.stringify(selector)}).focus()`);
  for (const ch of text) {
    await cdp.send("Input.insertText", { text: ch });
    await sleep(delay);
  }
  await evaluate(cdp, `document.querySelector(${JSON.stringify(selector)}).dispatchEvent(new Event('input', { bubbles: true }))`);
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
    "--window-size=1440,900",
    "about:blank",
  ], { stdio: "ignore" });

  let cdp;
  let recording = false;
  let frameIndex = 0;
  const manifest = [];
  const started = Date.now();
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
    await cdp.send("Emulation.setDeviceMetricsOverride", { width: 1440, height: 900, deviceScaleFactor: 1, mobile: false });
    await cdp.send("Page.navigate", { url: pathToFileURL(html).href });
    await sleep(1500);

    const capture = async () => {
      recording = true;
      while (recording) {
        const at = Date.now() - started;
        try {
          const result = await cdp.send("Page.captureScreenshot", { format: "jpeg", quality: 82 });
          const name = `frame-${String(frameIndex).padStart(5, "0")}.jpg`;
          writeFileSync(path.join(framesDir, name), Buffer.from(result.data, "base64"));
          manifest.push({ file: name, t_ms: at });
          frameIndex += 1;
        } catch (_) { /* page may be navigating */ }
        await sleep(130);
      }
    };
    const capturePromise = capture();
    await sleep(3500);

    const doc = await cdp.send("DOM.getDocument", { depth: -1 });
    const node = await cdp.send("DOM.querySelector", { nodeId: doc.root.nodeId, selector: "#bundle-file" });
    await cdp.send("DOM.setFileInputFiles", { nodeId: node.nodeId, files: [bundle] });
    await waitFor(cdp, "document.querySelector('#verify-pill') && document.querySelector('#verify-pill').textContent.includes('通过')", 20000);
    await sleep(9000);

    await evaluate(cdp, "document.querySelector('[data-step=card]').click()");
    await sleep(6000);
    await evaluate(cdp, "document.querySelector('.rules-card').scrollIntoView({ block: 'start' })");
    await sleep(1500);
    await evaluate(cdp, "document.querySelector('[data-rule=R-009]').click()");
    await sleep(2200);
    await evaluate(cdp, `(() => { const d = document.querySelector('#evidence-pane details.raw'); if (d) d.open = true; return true; })()`);
    await sleep(4500);
    await evaluate(cdp, "document.querySelector('#evidence-pane').scrollIntoView({ block: 'center' })");
    await sleep(1800);

    await evaluate(cdp, "document.querySelector('[data-step=repo]').click()");
    await sleep(1800);
    await typeInto(cdp, "#repo-path", "D:\\work\\lab-booking-b", 22);
    await typeInto(cdp, "#ws-path", "D:\\work\\agenttransfer-workspaces", 20);
    await sleep(1200);
    await evaluate(cdp, "document.querySelector('#command-list').scrollIntoView({ block: 'start' })");
    await sleep(4500);

    await evaluate(cdp, "document.querySelector('[data-step=trae]').click()");
    await sleep(1500);
    await evaluate(cdp, "document.querySelector('#prompt-text').scrollTop = 0");
    await sleep(4500);
    await evaluate(cdp, "document.querySelector('#prompt-text').scrollTop = 220");
    await sleep(2000);

    await evaluate(cdp, "document.querySelector('[data-step=accept]').click()");
    await sleep(1500);
    await evaluate(cdp, `(() => {
      const set = (id, value) => { const el = document.getElementById(id); el.value = value; el.dispatchEvent(new Event('input', { bubbles: true })); };
      set('rec-start', '2026-11-29T16:34:00+08:00');
      set('rec-end', '2026-11-29T16:36:47+08:00');
      set('rec-blocker', '无');
      set('rec-env', 'Python 3.13 / Git 2.56 / 无需联网');
      set('rec-biz', '无需解释');
      set('rec-commit', 'bc8a96d727bad1afdcd982e93f8a3aef2b12dda5');
      set('rec-tests', 'Ran 11 tests / OK / exit 0');
      set('rec-result', 'pass');
      return true;
    })()`);
    await evaluate(cdp, "document.querySelector('[data-check=tests]').click()");
    await sleep(5000);
    await evaluate(cdp, "document.querySelector('#accept-list').scrollIntoView({ block: 'start' })");
    await sleep(4000);
  } catch (error) {
    console.error("RECORD ERROR", error);
    process.exitCode = 1;
  } finally {
    recording = false;
    await sleep(400);
    if (cdp) {
      try { await cdp.send("Page.captureScreenshot", { format: "jpeg", quality: 82 }).then((r) => {
        const name = `frame-${String(frameIndex).padStart(5, "0")}.jpg`;
        writeFileSync(path.join(framesDir, name), Buffer.from(r.data, "base64"));
        manifest.push({ file: name, t_ms: Date.now() - started });
      }); } catch (_) { /* ignore */ }
      cdp.close();
    }
    chrome.kill();
    await sleep(500);
    try { rmSync(profile, { recursive: true, force: true }); } catch (_) { /* ignore */ }
  }

  writeFileSync(
    path.join(framesDir, "manifest.json"),
    JSON.stringify({ started_at: new Date(started).toISOString(), width: 1440, height: 900, frames: manifest }, null, 2) + "\n",
    "utf-8",
  );
  console.log("FRAMES", manifest.length, "in", ((Date.now() - started) / 1000).toFixed(1) + "s");
  if (!manifest.length) process.exit(1);

  const encoder = spawn("python", [
    path.join(path.dirname(fileURLToPath(import.meta.url)), "phase4_encode_video.py"),
    "--frames", framesDir,
    "--out", out,
    "--ffmpeg", ffmpeg,
  ], { stdio: "inherit" });
  await new Promise((resolve) => encoder.on("exit", resolve));
  if (encoder.exitCode !== 0) process.exit(1);
}

main();
