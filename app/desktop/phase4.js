/* AgentTransfer desktop takeover workbench.
 * Runs from file:// with no network, no build step and no dependencies.
 * The page is read-only: bundle checks happen in memory.
 */
(function () {
  "use strict";

  const DATA = JSON.parse(document.getElementById("at-data").textContent);
  const H = DATA.handoff;
  const META = DATA.meta;
  const BASELINE = DATA.baseline;
  const STEP_NAMES = { verify: "验证交接包", card: "看接手卡", repo: "关联仓库", trae: "在 TRAE 继续", accept: "验收与记录" };
  const STEP_ORDER = ["verify", "card", "repo", "trae", "accept"];
  const STATUS = {
    active: { label: "当前有效", cls: "active" },
    superseded: { label: "已被取代", cls: "superseded" },
    abandoned: { label: "已放弃", cls: "abandoned" },
    unresolved: { label: "待确认", cls: "unresolved" },
  };
  const TASK_STATUS = {
    in_progress: { label: "进行中", cls: "warn" },
    done: { label: "已完成", cls: "ok" },
    blocked: { label: "受阻", cls: "bad" },
    not_started: { label: "未开始", cls: "neutral" },
    unknown: { label: "未知", cls: "neutral" },
  };
  const METHOD = { auto_read: "自动读取", file_import: "文件导入", user_excerpt: "用户选定摘录" };
  const MODE = { ide_chat: "IDE 对话", desktop: "桌面端", cli: "CLI", solo: "SOLO", plugin: "插件", unknown: "未知" };

  const $ = (id) => document.getElementById(id);
  const esc = (value) =>
    String(value == null ? "" : value).replace(/[&<>"']/g, (ch) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[ch]));

  const store = {
    get(key, fallback) {
      try {
        const raw = localStorage.getItem(key);
        return raw == null ? fallback : JSON.parse(raw);
      } catch (_) {
        return fallback;
      }
    },
    set(key, value) {
      try { localStorage.setItem(key, JSON.stringify(value)); } catch (_) { /* file:// may block */ }
    },
  };

  const messageIndex = {};
  const sessionIndex = {};
  const sourceIndex = {};
  for (const source of H.source_and_scope.sources) {
    sourceIndex[source.source_id] = source;
    for (const session of source.sessions) {
      sessionIndex[source.source_id + "::" + session.session_id] = session;
      for (const message of session.messages) {
        messageIndex[source.source_id + "::" + session.session_id + "::" + message.message_id] = message;
      }
    }
  }
  const ruleById = {};
  for (const rule of H.rules) ruleById[rule.rule_id] = rule;
  let activeRuleId = ruleById["R-009"] ? "R-009" : (H.rules.find((rule) => rule.status === "active") || H.rules[0]).rule_id;
  let activeFilter = "all";
  let verified = null;
  let applied = null;

  const state = {
    steps: new Set(store.get("at.phase4.steps", [])),
    checklist: store.get("at.phase4.checklist", {}),
  };
  const markStep = (name) => {
    state.steps.add(name);
    store.set("at.phase4.steps", [...state.steps]);
    renderStepState();
  };
  const renderStepState = () => {
    document.querySelectorAll(".step").forEach((button) => {
      button.classList.toggle("done", state.steps.has(button.dataset.step));
    });
  };

  function toast(message) {
    let node = document.querySelector(".toast");
    if (!node) {
      node = document.createElement("div");
      node.className = "toast";
      node.setAttribute("role", "status");
      document.body.appendChild(node);
    }
    node.textContent = message;
    node.classList.add("show");
    clearTimeout(toast.timer);
    toast.timer = setTimeout(() => node.classList.remove("show"), 1800);
  }

  async function copyText(text, label) {
    try {
      await navigator.clipboard.writeText(text);
    } catch (_) {
      const box = document.createElement("textarea");
      box.value = text;
      box.style.position = "fixed";
      box.style.opacity = "0";
      document.body.appendChild(box);
      box.select();
      try { document.execCommand("copy"); } catch (_) { /* ignore */ }
      box.remove();
    }
    toast((label || "内容") + "已复制");
  }

  function quotePath(value, placeholder) {
    const text = (value || "").trim() || placeholder;
    return '"' + text.replace(/"/g, '\\"') + '"';
  }

  function packageDirFromLocation() {
    try {
      if (location.protocol !== "file:") return "";
      let path = decodeURIComponent(location.pathname || "");
      if (/^\/[A-Za-z]:/.test(path)) path = path.slice(1);
      path = path.replace(/\//g, "\\");
      const cut = path.lastIndexOf("\\");
      return cut > 0 ? path.slice(0, cut) : "";
    } catch (_) {
      return "";
    }
  }

  function showStep(name) {
    document.querySelectorAll(".panel").forEach((panel) => panel.classList.remove("active"));
    const panel = $("panel-" + name);
    if (panel) panel.classList.add("active");
    document.querySelectorAll(".step").forEach((button) => button.classList.toggle("active", button.dataset.step === name));
    $("crumb").textContent = STEP_NAMES[name] || "";
    document.querySelector(".main").scrollTop = 0;
    if (name === "card") markStep("card");
  }

  // ------------------------------------------------------------------
  // Static metadata
  // ------------------------------------------------------------------
  function renderMeta() {
    $("pkg-version").textContent = META.package_version;
    $("project-name").textContent = H.source_and_scope.project.display_name;
    $("project-route").textContent = META.route_label;
    $("project-baseline").textContent = "baseline " + H.git_scene.baseline_commit.short_sha;
    $("rail-sha").textContent = "SHA-256 " + META.bundle.sha256.slice(0, 16) + "…";
    $("expect-sha").textContent = META.bundle.sha256;
    $("expect-sub").textContent = META.bundle.bytes.toLocaleString() + " 字节 · " + META.bundle.handoff_id;
    $("inline-baseline").textContent = H.git_scene.baseline_commit.short_sha;
    $("inline-root").textContent = (H.git_scene.repository.root_commit_sha || "").slice(0, 12);
    $("exp-root").textContent = H.git_scene.repository.root_commit_sha || "未记录";
    $("exp-baseline").textContent = H.git_scene.baseline_commit.sha;
    $("foot-route").textContent = META.route_label;
    $("foot-version").textContent = "AgentTransfer " + META.package_version + " · 桌面接手件";
    $("pkg-folder-name").textContent = "AgentTransfer-" + META.package_version;
    $("btn-print").addEventListener("click", () => window.print());
  }

  // ------------------------------------------------------------------
  // Card rendering
  // ------------------------------------------------------------------
  function renderTaskCard() {
    const task = H.current_task;
    const status = TASK_STATUS[task.status] || TASK_STATUS.unknown;
    const frozen = (task.frozen_tests || []).map((path) => `<span class="chip bad">${esc(path)}</span>`).join("");
    $("task-card").innerHTML = `
      <div class="meta-row">
        <span class="pill ${status.cls}">${status.label}</span>
        <span class="pill neutral">用户已确认 · ${esc((task.confirmed_at || "").slice(0, 10))}</span>
        <span class="pill info">${H.rules.filter((rule) => rule.status === "active").length} 条当前规则</span>
      </div>
      <div class="task-title">${esc(task.title)}</div>
      <div class="subhead">已完成</div>
      <ul class="tight">${task.completed.map((item) => `<li>${esc(item)}</li>`).join("")}</ul>
      <div class="subhead">剩余</div>
      <ul class="tight">${task.remaining.map((item) => `<li>${esc(item)}</li>`).join("")}</ul>
      <div class="subhead">允许改动</div>
      <div class="chips">${task.allowed_paths.map((path) => `<span class="chip">${esc(path)}</span>`).join("")}</div>
      <div class="subhead">不得改动</div>
      <ul class="tight">${task.do_not_change.map((item) => `<li>${esc(item)}</li>`).join("")}</ul>
      <div class="subhead">冻结测试</div>
      <div class="chips">${frozen}</div>
      ${(task.open_questions || []).length ? `<div class="subhead">待确认问题</div><ul class="tight">${task.open_questions.map((item) => `<li>${esc(item)}</li>`).join("")}</ul>` : ""}
    `;
  }

  function renderGitCard() {
    const scene = H.git_scene;
    const staged = scene.staged.files.map((row) => row.path);
    const unstaged = scene.unstaged.files.map((row) => row.path);
    const untracked = scene.untracked.files.filter((row) => row.selected).map((row) => row.path);
    const excluded = scene.untracked.files.filter((row) => !row.selected).map((row) => row.path);
    const chips = (items) => items.length ? items.map((path) => `<span class="chip">${esc(path)}</span>`).join("") : `<span class="hint">无</span>`;
    $("git-card").innerHTML = `
      <h2>Git 现场与身份</h2>
      <div class="scene-list">
        <div class="scene-row"><span class="label">应用顺序</span><span class="value">${scene.apply_order.map(esc).join(" <span class='arrow'>→</span> ")}</span></div>
        <div class="scene-row"><span class="label">基线提交</span><span class="value"><code>${esc(scene.baseline_commit.short_sha)}</code> ${esc(scene.baseline_commit.subject)}</span></div>
        <div class="scene-row"><span class="label">根提交</span><span class="value"><code>${esc(scene.repository.root_commit_sha)}</code></span></div>
        <div class="scene-row"><span class="label">B 的判断</span><span class="value">现场不完全一致时创建仓库外 <code>worktree</code>；B 原目录保持原样</span></div>
      </div>
      <div class="subhead">暂存 ${staged.length}</div><div class="chips">${chips(staged)}</div>
      <div class="subhead">未暂存 ${unstaged.length}</div><div class="chips">${chips(unstaged)}</div>
      <div class="subhead">选中新文件 ${untracked.length}</div><div class="chips">${chips(untracked)}</div>
      ${excluded.length ? `<div class="subhead">未选中 / 不发送</div><div class="chips">${chips(excluded)}</div>` : ""}
      <div class="subhead">快照指纹</div>
      <div class="mono" style="font-size:10.5px;word-break:break-all">${esc(scene.snapshot.fingerprint)}</div>
    `;
  }

  function renderSources() {
    const rows = H.source_and_scope.sources.map((source) => {
      const selected = source.sessions.filter((session) => session.selection && session.selection.selected).length;
      return `<div class="source-row">
        <div><div class="name">${esc(source.product)}</div><div class="ver">${esc(source.version)} · ${esc(source.distribution)} · ${esc(MODE[source.mode] || source.mode)} · ${esc(METHOD[source.access.method] || source.access.method)}</div></div>
        <div class="sel">选中 ${selected} / ${source.sessions.length}</div>
      </div>`;
    }).join("");
    const gaps = H.source_and_scope.gaps.map((gap) => `<div>· ${esc(gap)}</div>`).join("");
    $("source-card").innerHTML = `<h2>来源与范围</h2>${rows}
      <div class="subhead">选择计数</div>
      <div class="hint">${esc(JSON.stringify(H.source_and_scope.selection_summary))}</div>
      <div class="gap-box"><b>证据缺口</b>${gaps}</div>`;
  }

  function renderFrozen() {
    const rows = H.current_task.frozen_tests.map((path) => {
      const hash = (BASELINE.test_hashes || {})[path] || "";
      return `<div class="source-row"><div><div class="name mono">${esc(path)}</div><div class="ver">${esc(hash.slice(0, 24))}…</div></div><div class="sel">只读</div></div>`;
    }).join("");
    const data = BASELINE.data_file;
    $("frozen-card").innerHTML = `<h2>冻结文件</h2>${rows}
      <div class="source-row"><div><div class="name mono">${esc(data.path)}</div><div class="ver">${esc(data.sha256.slice(0, 24))}…</div></div><div class="sel">只读</div></div>
      <div class="note" style="margin-top:12px">冻结测试可以由业务代码“接手前失败、接手后通过”，但文件字节不得变化。验收门会按 A 基线重新比对。</div>`;
  }

  function renderRules() {
    const filter = $("rule-filter");
    const options = [["all", "全部"], ["active", "当前有效"], ["history", "历史/待确认"]];
    filter.innerHTML = options.map(([key, label]) => `<button type="button" data-filter="${key}" class="${activeFilter === key ? "on" : ""}">${label}</button>`).join("");
    filter.querySelectorAll("button").forEach((button) => {
      button.addEventListener("click", () => { activeFilter = button.dataset.filter; renderRules(); });
    });
    const rules = H.rules.filter((rule) => {
      if (activeFilter === "active") return rule.status === "active";
      if (activeFilter === "history") return rule.status !== "active";
      return true;
    });
    $("rule-count").textContent = `(${H.rules.length})`;
    $("rule-list").innerHTML = rules.map((rule) => {
      const status = STATUS[rule.status] || STATUS.active;
      return `<button type="button" class="rule ${rule.rule_id === activeRuleId ? "active" : ""}" data-rule="${esc(rule.rule_id)}">
        <div class="rule-top"><span class="rule-id">${esc(rule.rule_id)}</span><span class="rule-topic">${esc(rule.topic)}</span><span class="status-dot ${status.cls}">${status.label}${rule.status === "superseded" && rule.superseded_by_rule_id ? " → " + esc(rule.superseded_by_rule_id) : ""}</span></div>
        <div class="rule-statement">${esc(rule.statement)}</div>
      </button>`;
    }).join("");
    $("rule-list").querySelectorAll(".rule").forEach((button) => {
      button.addEventListener("click", () => { activeRuleId = button.dataset.rule; renderRules(); });
    });
    const active = $("rule-list").querySelector(".rule.active");
    if (active) active.scrollIntoView({ block: "nearest" });
    renderEvidence();
  }

  function highlight(text, span) {
    if (!span || typeof span.start !== "number") return esc(text);
    return esc(text.slice(0, span.start)) + "<mark>" + esc(text.slice(span.start, span.end)) + "</mark>" + esc(text.slice(span.end));
  }

  function renderEvidence() {
    const rule = ruleById[activeRuleId];
    if (!rule) return;
    const status = STATUS[rule.status] || STATUS.active;
    let html = `<div class="evidence-title">${esc(rule.rule_id)} · ${esc(rule.topic)}
      <span class="status-dot ${status.cls}">${status.label}</span></div>
      <div class="evidence-statement">${esc(rule.statement)}</div>`;
    if (rule.rationale) html += `<div class="evidence-meta">理由：${esc(rule.rationale)}</div>`;
    for (const ref of rule.evidence_refs) {
      const source = sourceIndex[ref.source_id];
      const session = sessionIndex[ref.source_id + "::" + ref.session_id];
      const message = messageIndex[ref.source_id + "::" + ref.session_id + "::" + ref.message_id];
      const label = source ? source.product + " " + source.version : ref.source_id;
      html += `<div class="evidence-block">
        <div class="rule-id">${esc(ref.evidence_id)}</div>
        <blockquote>${esc(ref.quote)}</blockquote>
        <div class="evidence-meta">${esc(label)} · 会话 <code>${esc(ref.session_id)}</code> · 消息 <code>${esc(ref.message_id)}</code> · text[${ref.text_span.start}:${ref.text_span.end}]</div>
        ${ref.note ? `<div class="evidence-meta">${esc(ref.note)}</div>` : ""}
        ${message ? `<details class="raw"><summary>查看原文上下文${session ? " · " + esc(session.title.value) : ""}</summary><pre>${highlight(message.text, ref.text_span)}</pre></details>` : "<div class='evidence-meta'>原文未随本次交接发送，仅保留摘录。</div>"}
      </div>`;
    }
    html += `<div class="note" style="margin-top:12px">证据来自 A 选中的会话截止位置；页面不自动扩大范围。自动读取不可用的来源已标明“用户选定摘录 / 归属未核验”。</div>`;
    $("evidence-pane").innerHTML = html;
  }

  // ------------------------------------------------------------------
  // Bundle verification (browser-side light check)
  // ------------------------------------------------------------------
  function setProgress(percent, label) {
    $("progress-wrap").hidden = false;
    $("progress-bar").style.width = Math.max(0, Math.min(100, percent)) + "%";
    $("progress-label").textContent = label;
  }

  function readFile(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onprogress = (event) => {
        if (event.lengthComputable && event.total > 0) {
          setProgress(8 + (event.loaded / event.total) * 22, "读取文件 " + Math.round((event.loaded / event.total) * 100) + "%");
        }
      };
      reader.onload = () => resolve(reader.result);
      reader.onerror = () => reject(reader.error || new Error("文件读取失败"));
      reader.readAsArrayBuffer(file);
    });
  }

  async function sha256Bytes(bytes) {
    if (!(window.crypto && window.crypto.subtle)) throw new Error("当前浏览器不支持 WebCrypto，请改用命令行 inspect");
    const buffer = bytes instanceof Uint8Array ? bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength) : bytes;
    const digest = await window.crypto.subtle.digest("SHA-256", buffer);
    return [...new Uint8Array(digest)].map((byte) => byte.toString(16).padStart(2, "0")).join("");
  }

  function canonicalJson(value) {
    if (Array.isArray(value)) return "[" + value.map(canonicalJson).join(",") + "]";
    if (value && typeof value === "object") {
      return "{" + Object.keys(value).sort().map((key) => JSON.stringify(key) + ":" + canonicalJson(value[key])).join(",") + "}";
    }
    return JSON.stringify(value);
  }

  function decodeName(bytes) {
    return new TextDecoder("utf-8").decode(bytes);
  }

  function parseZip(buffer) {
    const view = new DataView(buffer);
    const bytes = new Uint8Array(buffer);
    let eocd = -1;
    const start = Math.max(0, bytes.length - 66000);
    for (let offset = bytes.length - 22; offset >= start; offset -= 1) {
      if (view.getUint32(offset, true) === 0x06054b50) { eocd = offset; break; }
    }
    if (eocd < 0) throw new Error("不是有效的 ZIP：找不到中央目录结尾");
    const entryCount = view.getUint16(eocd + 10, true);
    const centralOffset = view.getUint32(eocd + 16, true);
    if (entryCount > 2048) throw new Error("ZIP 条目数超过上限 2048");
    if (entryCount === 0) throw new Error("ZIP 为空");
    const entries = new Map();
    let total = 0;
    let cursor = centralOffset;
    for (let index = 0; index < entryCount; index += 1) {
      if (view.getUint32(cursor, true) !== 0x02014b50) throw new Error("ZIP 中央目录损坏");
      const method = view.getUint16(cursor + 10, true);
      const compressedSize = view.getUint32(cursor + 20, true);
      const uncompressedSize = view.getUint32(cursor + 24, true);
      const nameLength = view.getUint16(cursor + 28, true);
      const extraLength = view.getUint16(cursor + 30, true);
      const commentLength = view.getUint16(cursor + 32, true);
      const localOffset = view.getUint32(cursor + 42, true);
      const name = decodeName(bytes.subarray(cursor + 46, cursor + 46 + nameLength));
      if (!name || name.includes("\\") || name.startsWith("/") || name.split("/").some((part) => part === ".." || part === "")) {
        throw new Error("ZIP 条目路径不安全：" + name);
      }
      if (uncompressedSize > 50 * 1024 * 1024) throw new Error("单文件超过 50MB：" + name);
      if (view.getUint32(localOffset, true) !== 0x04034b50) throw new Error("ZIP 本地头损坏：" + name);
      const localNameLength = view.getUint16(localOffset + 26, true);
      const localExtraLength = view.getUint16(localOffset + 28, true);
      const dataStart = localOffset + 30 + localNameLength + localExtraLength;
      const compressed = bytes.subarray(dataStart, dataStart + compressedSize);
      entries.set(name, { name, method, compressed, size: uncompressedSize });
      total += uncompressedSize;
      if (total > 200 * 1024 * 1024) throw new Error("ZIP 解压后总大小超过上限");
      cursor += 46 + nameLength + extraLength + commentLength;
    }
    return entries;
  }

  async function inflateEntry(entry) {
    if (entry.method === 0) return entry.compressed;
    if (entry.method !== 8) throw new Error("不支持的压缩方法 " + entry.method + "：" + entry.name);
    if (typeof DecompressionStream !== "function") throw new Error("当前浏览器不支持 deflate-raw，请改用命令行 inspect");
    const stream = new Blob([entry.compressed]).stream().pipeThrough(new DecompressionStream("deflate-raw"));
    return new Uint8Array(await new Response(stream).arrayBuffer());
  }

  async function verifyBundle(file) {
    $("verify-result").hidden = true;
    const started = performance.now();
    try {
      setProgress(5, "准备读取 " + file.name);
      const buffer = await readFile(file);
      setProgress(32, "计算交接包 SHA-256");
      const bundleSha = await sha256Bytes(new Uint8Array(buffer));
      setProgress(50, "解析 ZIP 中央目录");
      const entries = parseZip(buffer);
      setProgress(62, "读取 manifest.json 与 handoff.json");
      if (!entries.has("manifest.json") || !entries.has("handoff.json")) throw new Error("包内缺少 manifest.json 或 handoff.json");
      const manifestBytes = await inflateEntry(entries.get("manifest.json"));
      const handoffBytes = await inflateEntry(entries.get("handoff.json"));
      const manifest = JSON.parse(new TextDecoder("utf-8").decode(manifestBytes));
      const handoff = JSON.parse(new TextDecoder("utf-8").decode(handoffBytes));
      setProgress(74, "逐文件复核 SHA-256");
      const checks = [];
      const add = (name, ok, detail) => checks.push({ name, ok, detail });
      add("交接包摘要", bundleSha === META.bundle.sha256, bundleSha);
      add("格式与版本", manifest.format === "agenttransfer.bundle" && manifest.format_version === "v0", manifest.format + " / " + manifest.format_version);
      add("handoff_id 一致", manifest.handoff_id === handoff.handoff_id, manifest.handoff_id);
      add("handoff.json 哈希", manifest.handoff_sha256 === await sha256Bytes(handoffBytes), manifest.handoff_sha256);
      add("快照指纹", manifest.snapshot_fingerprint === META.bundle.snapshot_fingerprint, manifest.snapshot_fingerprint);
      const files = Array.isArray(manifest.files) ? manifest.files : [];
      add("文件计数", manifest.file_count === files.length, String(files.length));
      const expectedNames = new Set(files.map((item) => item.path));
      expectedNames.add("manifest.json");
      const actualNames = new Set(entries.keys());
      const missing = [...expectedNames].filter((name) => !actualNames.has(name));
      const extra = [...actualNames].filter((name) => !expectedNames.has(name));
      add("ZIP 条目集合", missing.length === 0 && extra.length === 0, missing.length || extra.length ? "缺 " + missing.length + " / 多 " + extra.length : "一致");
      let fileOk = true;
      const rows = [];
      for (const item of files) {
        const entry = entries.get(item.path);
        let ok = false;
        let actual = "";
        if (entry) {
          const payload = await inflateEntry(entry);
          actual = await sha256Bytes(payload);
          ok = payload.length === item.bytes && actual === item.sha256;
        }
        fileOk = fileOk && ok;
        rows.push({ path: item.path, role: item.role, bytes: item.bytes, sha: item.sha256, ok });
      }
      add("逐文件字节 / SHA", fileOk, files.length + " 个文件");
      const digest = "sha256:" + await sha256Bytes(new TextEncoder().encode(canonicalJson(files)));
      add("manifest.digest", digest === manifest.digest, digest);
      const passed = checks.every((check) => check.ok);
      setProgress(100, passed ? "校验完成" : "校验发现问题");
      verified = { passed, file: file.name, sha: bundleSha, at: new Date().toISOString(), manifest, handoff, checks, elapsed_ms: Math.round(performance.now() - started) };
      renderVerifyResult(rows);
      if (passed) {
        markStep("verify");
        $("btn-open-materials").disabled = false;
      }
      updateTopStatus();
    } catch (error) {
      setProgress(100, "校验中止");
      verified = { passed: false, file: file.name, error: String(error.message || error), at: new Date().toISOString() };
      $("verify-result").hidden = false;
      $("verify-pill").className = "pill bad";
      $("verify-pill").textContent = "未通过";
      $("verify-title").textContent = "浏览器轻校验中止";
      $("verify-facts").innerHTML = `<div class="kv"><span>已选文件</span><b>${esc(file.name)}</b></div>
        <div class="kv"><span>原因</span><b>${esc(error.message || error)}</b></div>`;
      $("files-details").hidden = true;
      $("verify-next").innerHTML = `仍可查看接手卡：<button class="btn primary" type="button" onclick="document.querySelector('[data-step=card]').click()">继续看接手卡</button>
        <div class="hint" style="margin-top:8px">也可以在包目录运行 <code>python tools\\agenttransfer.py inspect handoff.agenttransfer</code> 做权威校验。</div>`;
      updateTopStatus();
    }
  }

  function renderVerifyResult(rows) {
    $("verify-result").hidden = false;
    const passed = verified.passed;
    $("verify-pill").className = "pill " + (passed ? "ok" : "bad");
    $("verify-pill").textContent = passed ? "通过" : "未通过";
    $("verify-title").textContent = passed ? "文件与本包签发摘要一致，可以继续" : "有检查未通过，请先不要恢复";
    $("verify-facts").innerHTML = [
      ["文件", verified.file],
      ["交接包 SHA-256", verified.sha],
      ["字节", META.bundle.bytes.toLocaleString()],
      ["handoff_id", META.bundle.handoff_id],
      ["快照指纹", META.bundle.snapshot_fingerprint],
      ["manifest 摘要", META.bundle.manifest_digest],
      ["规则 / 证据", H.rules.length + " / " + H.rules.reduce((sum, rule) => sum + rule.evidence_refs.length, 0)],
      ["耗时", verified.elapsed_ms + " ms"],
    ].map(([key, value]) => `<div class="kv"><span>${esc(key)}</span><b class="mono">${esc(value)}</b></div>`).join("");
    $("files-details").hidden = false;
    $("files-table").innerHTML = `<thead><tr><th>文件</th><th>角色</th><th>字节</th><th>SHA-256</th><th>结果</th></tr></thead><tbody>` +
      rows.map((row) => `<tr><td class="mono">${esc(row.path)}</td><td>${esc(row.role)}</td><td>${row.bytes}</td><td class="mono">${esc(row.sha)}</td><td><span class="pill ${row.ok ? "ok" : "bad"}">${row.ok ? "pass" : "fail"}</span></td></tr>`).join("") +
      "</tbody>";
    const failed = (verified.checks || []).filter((check) => !check.ok);
    $("verify-next").innerHTML = passed
      ? `下一步：<button class="btn primary" type="button" onclick="document.querySelector('[data-step=card]').click()">看接手卡</button>
         <span class="hint" style="margin-left:8px">恢复前再运行一次命令行 <code>inspect</code>。</span>`
      : `未通过：${failed.map((check) => esc(check.name)).join("、")}。保留当前文件，先运行 <code>python tools\\agenttransfer.py inspect handoff.agenttransfer</code>，或重新下载原包；不要直接 apply。`;
  }

  function bindVerify() {
    const input = $("bundle-file");
    const drop = $("drop");
    $("btn-pick").addEventListener("click", () => input.click());
    input.addEventListener("change", () => { if (input.files && input.files[0]) verifyBundle(input.files[0]); });
    ["dragenter", "dragover"].forEach((name) => drop.addEventListener(name, (event) => { event.preventDefault(); drop.classList.add("over"); }));
    ["dragleave", "drop"].forEach((name) => drop.addEventListener(name, (event) => { event.preventDefault(); drop.classList.remove("over"); }));
    drop.addEventListener("drop", (event) => {
      const file = event.dataTransfer && event.dataTransfer.files && event.dataTransfer.files[0];
      if (file) verifyBundle(file);
    });
  }

  // ------------------------------------------------------------------
  // Actual receive report (the only source of workspace paths)
  // ------------------------------------------------------------------
  function applyStateName() {
    if (applied) return applied.passed ? "applied" : "report_error";
    if (verified && verified.passed === false) return "verify_failed";
    if (verified && verified.passed) return "preflight";
    return "archive";
  }

  const APPLY_STATES = {
    archive: ["尚未验包", "neutral", "已打开解压目录；还没有选择交接包。"],
    verify_failed: ["验包失败", "bad", "先不要 apply；重新下载原包或用命令行 inspect 复核。"],
    preflight: ["预检完成 · 待接收", "info", "包已通过浏览器轻校验；运行 apply 后把 receive-report.json 读回页面。"],
    applied: ["已接收", "ok", "后续命令使用接收报告里的实际工作区与材料路径。"],
    report_error: ["报告不匹配", "bad", "接收报告与当前包不一致；先不要继续。"],
  };

  function updateTopStatus() {
    const name = applyStateName();
    const [label, cls, hint] = APPLY_STATES[name];
    const report = appliedReport();
    const suffix = name === "applied" && report ? " · " + ((report.scene || {}).decision || "") : "";
    $("status-pill").className = "pill " + cls;
    $("status-pill").textContent = label + suffix;
    $("status-pill").title = hint;
  }

  function readText(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result || ""));
      reader.onerror = () => reject(reader.error || new Error("文件读取失败"));
      reader.readAsText(file, "utf-8");
    });
  }

  function validateReport(report) {
    const checks = [];
    const add = (name, ok, detail) => checks.push({ name, ok, detail });
    add("result=success", report.result === "success", report.result);
    add("handoff_id", report.handoff_id === META.bundle.handoff_id, report.handoff_id);
    const bundleSha = (report.bundle || {}).sha256;
    add("bundle.sha256", bundleSha === META.bundle.sha256, bundleSha);
    const scene = report.scene || {};
    add("scene.decision", scene.decision === "worktree" || scene.decision === "existing", scene.decision);
    const next = report.next || {};
    add("next.open_directory", !!next.open_directory, next.open_directory);
    add("next.instruction_file", !!next.instruction_file, next.instruction_file);
    add("next.handoff_md", !!next.handoff_md, next.handoff_md);
    add("next.evidence_md", !!next.evidence_md, next.evidence_md);
    add("materials.path", !!(report.materials || {}).path, (report.materials || {}).path);
    const samePath = normalizePath(scene.workspace) && normalizePath(scene.workspace) === normalizePath(next.open_directory);
    add("scene.workspace = next.open_directory", samePath, scene.workspace);
    return { checks, passed: checks.every((check) => check.ok) };
  }

  async function loadReport(file) {
    try {
      const report = JSON.parse(await readText(file));
      const validation = validateReport(report);
      applied = { report, file: file.name, at: new Date().toISOString(), ...validation };
    } catch (error) {
      applied = { file: file.name, at: new Date().toISOString(), passed: false, checks: [], error: String(error.message || error) };
    }
    renderReportState();
    if (applied.passed) {
      markStep("repo");
      toast("实际接收报告已读取");
    } else {
      toast(applied.error ? "接收报告读取失败" : "接收报告与当前包不一致");
    }
  }

  function renderReportState() {
    const pill = $("report-pill");
    const facts = $("report-facts");
    const next = $("report-next");
    const promptState = $("prompt-state");
    if (!applied) {
      pill.className = "pill neutral";
      pill.textContent = "未读取";
      facts.hidden = true;
      next.hidden = false;
      next.innerHTML = `<b>当前状态：解压目录已打开，尚未读取接收报告。</b>
        <div class="hint" style="margin-top:6px">流程：验包 → apply → 读取 receive-report.json。读取后，工作区、材料、TRAE 指令和验收命令都会改用报告里的实际路径。</div>`;
      promptState.className = "pill warn";
      promptState.textContent = "等待接收报告";
      updateTopStatus();
      renderCommands();
      return;
    }
    if (applied.error) {
      pill.className = "pill bad";
      pill.textContent = "读取失败";
      facts.hidden = true;
      next.hidden = false;
      next.innerHTML = `<b>无法读取 ${esc(applied.file)}。</b> ${esc(applied.error)}
        <div class="hint" style="margin-top:6px">请确认选择的是 apply 生成的 <code>receive-report.json</code>，不是旧的或其他包的副本。</div>`;
      promptState.className = "pill bad";
      promptState.textContent = "报告读取失败";
      updateTopStatus();
      renderCommands();
      return;
    }
    const report = applied.report;
    const scene = report.scene || {};
    const nextInfo = report.next || {};
    const progress = report.progress || {};
    const failed = (applied.checks || []).filter((check) => !check.ok);
    pill.className = "pill " + (applied.passed ? "ok" : "bad");
    pill.textContent = applied.passed ? "已读取 · 与当前包一致" : "与当前包不一致";
    facts.hidden = false;
    facts.innerHTML = [
      ["报告文件", applied.file],
      ["result", report.result],
      ["handoff_id", report.handoff_id],
      ["bundle SHA-256", String((report.bundle || {}).sha256 || "").slice(0, 16) + "…"],
      ["恢复模式", scene.decision],
      ["实际工作区", nextInfo.open_directory],
      ["已有接手进度", report.repeat ? `是 · 提交 ${progress.commits_ahead || 0} · 暂存 ${(progress.staged || []).length} · 未暂存 ${(progress.unstaged || []).length} · 未跟踪 ${(progress.untracked || []).length}` : "否"],
    ].map(([key, value]) => `<div class="kv"><span>${esc(key)}</span><b class="mono">${esc(value)}</b></div>`).join("");
    next.hidden = false;
    if (applied.passed) {
      const repeat = report.repeat === true;
      next.innerHTML = `<b>已切换到报告的实际路径。</b>
        <div class="hint" style="margin-top:6px">工作区：<code>${esc(nextInfo.open_directory)}</code></div>
        <div class="hint">接手指令：<code>${esc(nextInfo.instruction_file)}</code></div>
        ${repeat ? `<div class="note" style="margin-top:10px"><b>已有接手进度：</b>报告显示目标目录在 apply 开始前已存在，工具没有重复应用、没有覆盖文件、没有重置 HEAD。继续使用上面的工作区；不要再次 apply，也不要 reset。</div>` : `<div class="hint" style="margin-top:6px">本次为新恢复（${esc(scene.decision)}）。材料存在性以 CLI 输出为准。</div>`}`;
      promptState.className = repeat ? "pill warn" : "pill ok";
      promptState.textContent = repeat ? "已有接手进度" : "已读取实际报告";
    } else {
      next.innerHTML = `<b>报告与当前包不一致，未启用其中的路径。</b>
        <div class="hint" style="margin-top:6px">未通过：${failed.map((check) => esc(check.name)).join("、") || "报告结构不完整"}</div>
        <div class="hint">下一步：选择当前包 apply 生成的 receive-report.json；如果刚重复 apply，报告应显示已有接手进度。不要混用旧包的路径。</div>`;
      promptState.className = "pill bad";
      promptState.textContent = "报告不匹配";
    }
    updateTopStatus();
    renderCommands();
  }

  function bindReport() {
    const input = $("report-file");
    const drop = $("report-drop");
    $("btn-pick-report").addEventListener("click", () => input.click());
    input.addEventListener("change", () => { if (input.files && input.files[0]) loadReport(input.files[0]); });
    ["dragenter", "dragover"].forEach((name) => drop.addEventListener(name, (event) => { event.preventDefault(); drop.classList.add("over"); }));
    ["dragleave", "drop"].forEach((name) => drop.addEventListener(name, (event) => { event.preventDefault(); drop.classList.remove("over"); }));
    drop.addEventListener("drop", (event) => {
      const file = event.dataTransfer && event.dataTransfer.files && event.dataTransfer.files[0];
      if (file) loadReport(file);
    });
  }

  // ------------------------------------------------------------------
  // Environment, repo commands and prompt
  // ------------------------------------------------------------------
  function renderEnv() {
    const items = [
      ["安全上下文", window.isSecureContext ? "是" : "否", !!window.isSecureContext],
      ["WebCrypto SHA-256", !!(window.crypto && window.crypto.subtle) ? "可用" : "不可用", !!(window.crypto && window.crypto.subtle)],
      ["deflate-raw 解压", typeof DecompressionStream === "function" ? "可用" : "不可用", typeof DecompressionStream === "function"],
      ["File API", typeof FileReader === "function" ? "可用" : "不可用", typeof FileReader === "function"],
    ];
    $("env-grid").innerHTML = items.map(([key, value, ok]) => `<div class="env-item"><div class="k">${esc(key)}</div><div class="v" style="color:${ok ? "var(--ok)" : "var(--bad)"}">${esc(value)}</div></div>`).join("");
    const ok = items.every((item) => item[2]);
    $("env-pill").className = "pill " + (ok ? "ok" : "warn");
    $("env-pill").textContent = ok ? "页面能力可用" : "能力受限";
    if (!ok) toast("页面能力受限，请用命令行完成验包");
  }

  function getPaths() {
    const pkg = ($("pkg-path").value || "").trim() || packageDirFromLocation();
    const repo = ($("repo-path").value || "").trim();
    const ws = ($("ws-path").value || "").trim();
    return { pkg, repo, ws };
  }

  function dirOf(path) {
    const text = String(path || "");
    const cut = Math.max(text.lastIndexOf("\\"), text.lastIndexOf("/"));
    return cut > 0 ? text.slice(0, cut) : "";
  }

  function normalizePath(value) {
    return String(value || "").trim().replace(/\//g, "\\").replace(/\\+$/, "").toLowerCase();
  }

  function isSha(value) {
    return /^[0-9a-f]{40}$/i.test(String(value || "").trim());
  }

  function appliedReport() {
    return applied && applied.passed ? applied.report : null;
  }

  function actualWorkspace() {
    const report = appliedReport();
    return report ? String((report.next || {}).open_directory || "") : "";
  }

  function actualMaterials() {
    const report = appliedReport();
    if (!report) return "";
    return String((report.materials || {}).path || dirOf((report.next || {}).instruction_file || ""));
  }

  function workspaceCheckCommand(workspace) {
    return `python tools\\review_gate.py --check workspace --repo ${quotePath(workspace, "<实际工作区>")} --baseline baseline\\source-baseline.json --out ..\\agenttransfer-accept\\workspace-check.json`;
  }

  function firstCommitCommand(workspace, commit) {
    const sha = isSha(commit) ? commit.trim() : "<首次提交 SHA>";
    return `python tools\\review_gate.py --check first-commit --repo ${quotePath(workspace, "<实际工作区>")} --commit ${sha} --baseline baseline\\source-baseline.json --out ..\\agenttransfer-accept\\first-commit.json`;
  }

  function rerunCommands(workspace, commit) {
    const sha = isSha(commit) ? commit.trim() : "<首次提交 SHA>";
    const dest = workspace ? dirOf(workspace) + "\\verify-runs\\phase5" : "";
    const destQ = quotePath(dest, "<独立复跑目录>");
    return [
      `git -c core.autocrlf=false clone ${quotePath(workspace, "<实际工作区>")} ${destQ}`,
      `git -C ${destQ} checkout ${sha}`,
      workspaceCheckCommand(dest),
    ].join("\n");
  }

  function commands() {
    const { pkg, repo, ws } = getPaths();
    const repoQ = quotePath(repo, "<B 仓库路径>");
    const wsQ = quotePath(ws, "<工作区根>");
    const pkgQ = quotePath(pkg, "<包目录>");
    const report = appliedReport();
    const workspace = actualWorkspace();
    const commit = ($("rec-commit").value || "").trim();
    if (report) {
      const decision = (report.scene || {}).decision || "unknown";
      const repeat = report.repeat === true;
      const workspaceQ = quotePath(workspace, "<实际工作区>");
      return [
        {
          title: "进入包目录",
          desc: "后面的命令都从这里运行；路径含中文或空格时保留引号。",
          code: `Set-Location ${pkgQ}`,
        },
        {
          title: "检查环境与包摘要",
          desc: "只读；输出 Python / Git 版本、包 SHA-256、SHA256SUMS 与关键文件检查。",
          code: "python tools\\doctor.py",
        },
        {
          title: "只读验包（权威）",
          desc: "校验 ZIP、Schema、补丁、选中文件、快照指纹；不会写仓库。",
          code: "python tools\\agenttransfer.py inspect handoff.agenttransfer",
        },
        {
          title: "核对实际接手工作区",
          desc: `路径来自 receive-report.json（${decision}）。${repeat ? "报告显示这是重复 apply：工作区、暂存区和提交已原样保留。" : ""}`,
          code: `git -C ${workspaceQ} rev-parse HEAD\ngit -C ${workspaceQ} status --porcelain`,
        },
        {
          title: "工作区检查（可在提交前）",
          desc: "检查当前目录的冻结文件、接口和全量测试，并记录 head_at_check 与 dirty；不要求先提交。",
          code: workspaceCheckCommand(workspace),
        },
        {
          title: "指定首次提交验收（提交后）",
          desc: "填入 40 位首次提交 SHA。校验单父、父提交=基线、改动范围、该提交中的冻结文件，再用独立干净副本实跑测试。",
          code: firstCommitCommand(workspace, commit),
        },
        {
          title: "独立复跑（普通克隆）",
          desc: "在包外的新目录 checkout 首次提交，再跑一次工作区检查；不复用接手工作区。",
          code: rerunCommands(workspace, commit),
        },
      ];
    }
    return [
      {
        title: "进入包目录",
        desc: "后面的命令都从这里运行；路径含中文或空格时保留引号。",
        code: `Set-Location ${pkgQ}`,
      },
      {
        title: "检查环境与包摘要",
        desc: "只读；输出 Python / Git 版本、包 SHA-256、SHA256SUMS 与关键文件检查。",
        code: "python tools\\doctor.py",
      },
      {
        title: "只读验包（权威）",
        desc: "校验 ZIP、Schema、补丁、选中文件、快照指纹；不会写仓库。",
        code: "python tools\\agenttransfer.py inspect handoff.agenttransfer",
      },
      {
        title: "核对 B 的仓库身份",
        desc: "HEAD 应为基线；第一条历史应为根提交。先记录 apply 前的 status。",
        code: `git -C ${repoQ} rev-parse HEAD\ngit -C ${repoQ} log --format=%H --reverse\ngit -C ${repoQ} status --porcelain`,
      },
      {
        title: "隔离恢复",
        desc: "目标目录已存在时先核对归属：能核实就返回继续路径；不能核实就停止。不删除已有文件、不改 Git 状态、不重置提交。",
        code: `python tools\\agenttransfer.py apply handoff.agenttransfer --repo ${repoQ} --workspace-root ${wsQ}`,
      },
      {
        title: "如果 B 还没有这个仓库（可选）",
        desc: "用包内源码基线新建一个已有 Git 历史的检出；已有仓库时跳过。",
        code: `git clone baseline\\agenttransfer-lab-booking.bundle ${repoQ}`,
        optional: true,
      },
      {
        title: "把接收报告读回页面",
        desc: "在“读取实际接收报告”选择 apply 生成的 receive-report.json；之后的工作区、材料和验收命令都改用报告实际路径。",
        code: `Get-ChildItem -Recurse -Filter receive-report.json ${quotePath(ws, "<工作区根>")}`,
      },
    ];
  }

  function renderCommands() {
    const { repo, ws } = getPaths();
    $("path-warn").hidden = !!(repo && ws) || !!appliedReport();
    const list = commands();
    $("command-list").innerHTML = list.map((item, index) => `
      <li class="command-item">
        <div class="command-head"><span class="n">${index + 1}</span><b>${esc(item.title)}</b>${item.optional ? '<span class="pill neutral">可选</span>' : ""}<button class="btn ghost copy" type="button" data-copy="${index}">复制</button></div>
        <div class="command-body"><div class="hint" style="margin-bottom:6px">${esc(item.desc)}</div><div class="codeblock">${esc(item.code)}</div></div>
      </li>`).join("");
    $("command-list").querySelectorAll("[data-copy]").forEach((button) => {
      button.addEventListener("click", () => copyText(list[Number(button.dataset.copy)].code, "命令"));
    });
    $("btn-copy-all").onclick = () => copyText(list.filter((item) => !item.optional).map((item) => item.code).join("\n"), "全部命令");
    $("btn-open-materials").onclick = () => copyText(actualMaterials() || "尚未读取 receive-report.json", "材料目录");
    $("btn-open-materials").disabled = false;
    const prompt = buildPrompt();
    $("prompt-text").value = prompt;
    $("btn-copy-prompt").onclick = () => { copyText(prompt, "接手指令"); markStep("trae"); };
    renderAcceptanceCommands(actualWorkspace(), ($("rec-commit").value || "").trim());
  }

  function buildPrompt() {
    const report = appliedReport();
    const task = H.current_task;
    const frozen = task.frozen_tests.map((path) => "`" + path + "`").join("、");
    const commands = task.verification.commands.map((item) => "- `" + item.command + "`（预期：" + item.expected + "）").join("\n");
    if (!report) {
      return `你正在接手项目「${H.source_and_scope.project.display_name}」。

当前还没有读取 receive-report.json。请先在包目录运行：
python tools\\agenttransfer.py apply handoff.agenttransfer --repo "<B 仓库>" --workspace-root "<仓库外工作区>"

成功后把生成的 receive-report.json 读回 AgentTransfer.html；页面会使用报告里的实际工作区、材料和验收路径生成这份指令，不会按目录名猜测。

已知硬约束（先记住，不要改）：
- 冻结测试：${frozen}；不得改 data/reservations.json。
- 不得改 create_reservation 公共接口签名。
- 只允许改 app/、tests/、README.md、docs/。
- 剩余任务：
${task.remaining.map((item) => "- " + item).join("\n")}`;
    }
    const next = report.next || {};
    const scene = report.scene || {};
    const progress = report.progress || {};
    const repeatLine = report.repeat
      ? `是（已有接手进度）。当前 HEAD：${scene.head || "未知"}；领先基线 ${progress.commits_ahead || 0} 个提交；暂存 ${(progress.staged || []).length}、未暂存 ${(progress.unstaged || []).length}、未跟踪 ${(progress.untracked || []).length}。不要 reset、不要重新 apply、不要覆盖已有改动。`
      : "否（本次新恢复的工作区）。";
    return `你正在接手项目「${H.source_and_scope.project.display_name}」。

以下路径全部来自实际接收报告（receive-report.json），不要改成猜的目录：
- 接手指令文件：${next.instruction_file}
- 接手卡：${next.handoff_md}
- 证据原文：${next.evidence_md}
- 可读材料目录（只读，不参与提交）：${(report.materials || {}).path || ""}
- 可接手的代码目录：${next.open_directory}
- 恢复模式：${scene.decision}；基线：${H.git_scene.baseline_commit.short_sha}；工作区 HEAD：${scene.head || "未知"}
- 已有接手进度：${repeatLine}

请先只读核对，不要先改代码：
1. 打开接手指令文件，说清当前任务、已完成/剩余、允许改动范围和不得改动项。
2. 打开接手卡与证据原文，核对关键规则；旧规则/已放弃方案不得重新启用。
3. 核对 Git 现场：暂存 ${H.git_scene.staged.file_count} 个文件、未暂存 ${H.git_scene.unstaged.file_count} 个文件、选中新文件 ${H.git_scene.untracked.files.filter((row) => row.selected).length} 个；如果报告显示已有接手进度，以报告中的 progress 为准。
4. 不得修改冻结测试：${frozen}；不得改 data/reservations.json，不得改 create_reservation 公共接口签名。
5. 保留已有半成品，只完成剩余任务：
${task.remaining.map((item) => "- " + item).join("\n")}
6. 先做工作区检查（可以提交前），再做首次提交，最后用指定 SHA 做首次提交验收与独立复跑。
7. 如果报告、材料和工作区对不上，停止并说明具体缺项；不要删除或重置已有目录。

验证命令（先说明，再执行）：
${commands}

完成后报告：修改文件、测试命令与实际退出码、首次提交 SHA、冻结测试是否保持字节不变、工作区检查与首次提交验收结果。`;
  }

  function bindRepo() {
    const pkg = $("pkg-path");
    const saved = store.get("at.phase4.paths", {});
    pkg.value = saved.pkg || packageDirFromLocation();
    $("repo-path").value = saved.repo || "";
    $("ws-path").value = saved.ws || "";
    const save = () => {
      const paths = getPaths();
      store.set("at.phase4.paths", paths);
      renderCommands();
      if (paths.repo) markStep("repo");
    };
    [pkg, $("repo-path"), $("ws-path")].forEach((input) => input.addEventListener("input", save));
    $("btn-check-env").addEventListener("click", renderEnv);
    renderCommands();
  }

  // ------------------------------------------------------------------
  // Acceptance and record
  // ------------------------------------------------------------------
  const CHECKS = [
    ["inspect", "已运行只读 inspect", "输出 BUNDLE OK，包摘要与页面一致。"],
    ["apply", "已运行 apply 并读取实际接收报告", "报告 result=success，handoff_id 与 bundle SHA-256 与当前包一致。"],
    ["b-original", "B 原目录未被改动", "apply 前后 git status 一致，报告里 b_original_unchanged=true。"],
    ["read-card", "新 TRAE 会话已核对任务、规则与证据", "能说清剩余任务和三条关键限制。"],
    ["scope", "只改允许范围", "仅 app/、tests/、README.md、docs/；冻结测试与 data/reservations.json 字节未变。"],
    ["workspace-check", "工作区检查通过（可在提交前）", "冻结文件、接口、全量测试通过；记录 head_at_check 与 dirty。"],
    ["first-commit", "指定首次提交验收通过", "单父、父提交=基线、范围合规、该提交中的冻结文件未变；独立干净副本实跑测试通过。"],
    ["rerun", "独立复跑通过", "普通克隆 checkout 首次提交后，工作区检查再次 PASS。"],
    ["record", "已记录用时与帮助", "开始/结束时间、首次卡点、环境帮助、业务解释均已填写。"],
  ];

  function expectedGrid(rows, target) {
    $(target).innerHTML = rows.map(([key, value]) => `<div><span>${esc(key)}</span><b>${esc(value)}</b></div>`).join("");
  }

  function renderAcceptanceCommands(workspace, commit) {
    const hasWorkspace = !!workspace;
    const commitValue = isSha(commit) ? "填入的 " + commit.trim().slice(0, 12) + "…" : "填入 40 位 SHA";
    const workspaceCmd = hasWorkspace
      ? workspaceCheckCommand(workspace)
      : "先读取实际接收报告，命令才会使用真实工作区路径。";
    $("workspace-check-command").textContent = workspaceCmd;
    $("btn-copy-workspace-check").onclick = () => copyText(workspaceCmd, "工作区检查命令");
    expectedGrid([
      ["检查类型", "workspace"],
      ["检查对象", hasWorkspace ? workspace : "待读取报告"],
      ["记录", "head_at_check / dirty"],
      ["冻结文件", "2 个测试 + data/reservations.json"],
      ["预期", "REVIEW GATE PASS (workspace)"],
    ], "workspace-check-expected");

    const firstCmd = hasWorkspace
      ? firstCommitCommand(workspace, commit)
      : "先读取实际接收报告，并填入 40 位首次提交 SHA。";
    $("first-commit-command").textContent = firstCmd;
    $("btn-copy-first-commit").onclick = () => copyText(firstCmd, "首次提交验收命令");
    expectedGrid([
      ["检查类型", "first-commit"],
      ["测试提交", commitValue],
      ["父提交", "必须等于基线 " + H.git_scene.baseline_commit.short_sha],
      ["改动范围", "app/ tests/ README.md docs/"],
      ["冻结文件", "在该提交中逐字节核对"],
      ["独立副本", "git archive 后实跑 11 个测试"],
      ["预期", "REVIEW GATE PASS (first-commit)"],
    ], "first-commit-expected");

    const rerun = hasWorkspace
      ? rerunCommands(workspace, commit)
      : "先读取实际接收报告，并填入 40 位首次提交 SHA。";
    $("rerun-command").textContent = rerun;
  }

  function renderAcceptance() {
    $("accept-list").innerHTML = CHECKS.map(([key, title, desc]) => `
      <label class="check-item"><input type="checkbox" data-check="${key}" ${state.checklist[key] ? "checked" : ""}>
        <span><span class="t">${esc(title)}</span><span class="d">${esc(desc)}</span></span>
      </label>`).join("");
    $("accept-list").querySelectorAll("input").forEach((input) => {
      input.addEventListener("change", () => {
        state.checklist[input.dataset.check] = input.checked;
        store.set("at.phase4.checklist", state.checklist);
        updateAcceptance();
      });
    });
    updateAcceptance();
  }

  function updateAcceptance() {
    const done = CHECKS.filter(([key]) => state.checklist[key]).length;
    $("accept-pill").textContent = done + " / " + CHECKS.length;
    $("accept-pill").className = "pill " + (done === CHECKS.length ? "ok" : "neutral");
    if (done === CHECKS.length) markStep("accept");
  }

  const RECORD_FIELDS = ["rec-start", "rec-end", "rec-blocker", "rec-env", "rec-biz", "rec-commit", "rec-tests", "rec-result"];

  function bindRecord() {
    const saved = store.get("at.phase4.record", {});
    for (const id of RECORD_FIELDS) {
      const node = $(id);
      if (saved[id] != null) node.value = saved[id];
      node.addEventListener("input", () => {
        const record = {};
        for (const field of RECORD_FIELDS) record[field] = $(field).value;
        store.set("at.phase4.record", record);
      });
    }
    $("rec-commit").addEventListener("input", () => renderCommands());
    $("btn-export-record").addEventListener("click", exportRecord);
  }

  function exportRecord() {
    const record = {};
    for (const id of RECORD_FIELDS) record[id] = $(id).value;
    const payload = {
      record_version: "agenttransfer.takeover-record.v0",
      exported_at: new Date().toISOString(),
      package: {
        package_version: META.package_version,
        built_at: META.built_at,
        route: META.route_id,
        bundle_sha256: META.bundle.sha256,
        handoff_id: META.bundle.handoff_id,
        snapshot_fingerprint: META.bundle.snapshot_fingerprint,
      },
      verified_bundle: verified ? {
        passed: verified.passed,
        file: verified.file,
        sha256: verified.sha,
        checked_at: verified.at,
        elapsed_ms: verified.elapsed_ms,
        failed_checks: (verified.checks || []).filter((check) => !check.ok).map((check) => check.name),
      } : null,
      checklist: CHECKS.map(([key, title]) => ({ key, title, checked: !!state.checklist[key] })),
      apply_state: applyStateName(),
      receive_report: appliedReport() ? {
        file: applied.file,
        loaded_at: applied.at,
        result: applied.report.result,
        handoff_id: applied.report.handoff_id,
        bundle_sha256: (applied.report.bundle || {}).sha256,
        decision: (applied.report.scene || {}).decision,
        workspace: (applied.report.next || {}).open_directory,
        instruction_file: (applied.report.next || {}).instruction_file,
        handoff_md: (applied.report.next || {}).handoff_md,
        evidence_md: (applied.report.next || {}).evidence_md,
        materials: (applied.report.materials || {}).path,
        repeat: applied.report.repeat === true,
        progress: applied.report.progress || null,
        validation: applied.checks,
      } : (applied ? { file: applied.file, error: applied.error || "报告与当前包不一致", validation: applied.checks || [] } : null),
      record,
      browser: {
        user_agent: navigator.userAgent,
        secure_context: !!window.isSecureContext,
        file_protocol: location.protocol === "file:",
      },
      limits: [
        "页面只做浏览器轻校验与接收报告核对，不创建 worktree、不改仓库。",
        "材料、工作区与验收路径以 receive-report.json 为准；文件存在性由 CLI 确认。",
        "同机模拟结果不能替代异机真人实测。",
      ],
    };
    const blob = new Blob([JSON.stringify(payload, null, 2) + "\n"], { type: "application/json;charset=utf-8" });
    const link = document.createElement("a");
    link.href = URL.createObjectURL(blob);
    link.download = "agenttransfer-takeover-record.json";
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(link.href), 1000);
    toast("接手记录已导出");
  }

  // ------------------------------------------------------------------
  // Boot
  // ------------------------------------------------------------------
  document.querySelectorAll(".step").forEach((button) => {
    button.addEventListener("click", () => showStep(button.dataset.step));
  });
  renderMeta();
  renderTaskCard();
  renderGitCard();
  renderSources();
  renderFrozen();
  renderRules();
  bindVerify();
  bindReport();
  bindRepo();
  renderAcceptance();
  bindRecord();
  renderReportState();
  renderStepState();
  renderEnv();
  if (META.limitations && META.limitations.length) {
    const foot = document.querySelector(".foot");
    const note = document.createElement("span");
    note.textContent = META.limitations[0];
    foot.appendChild(note);
  }
})();
