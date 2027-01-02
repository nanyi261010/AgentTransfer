/* AgentTransfer local host workbench.
 * Talks only to the fixed local API exposed by tools/agenttransfer_host.py.
 * Backend results are rendered as data; no imported content is executed.
 */
(function () {
  "use strict";

  const TOKEN = (document.querySelector('meta[name="at-token"]') || {}).content || "";
  const $ = (id) => document.getElementById(id);
  const esc = (value) =>
    String(value == null ? "" : value).replace(/[&<>"']/g, (ch) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[ch]));
  const fmtBytes = (value) => {
    const n = Number(value || 0);
    return n.toLocaleString("zh-CN") + " 字节";
  };
  const shortSha = (value, size) => String(value || "").slice(0, size || 12);
  const normalizePath = (value) => String(value || "").trim().replace(/\//g, "\\").replace(/\\+$/, "").toLowerCase();
  const isSha = (value) => /^[0-9a-f]{40}$/i.test(String(value || "").trim());
  const quote = (value, placeholder) => '"' + String(value || placeholder).replace(/"/g, '\\"') + '"';
  const dirOf = (value) => {
    const text = String(value || "");
    const cut = Math.max(text.lastIndexOf("\\"), text.lastIndexOf("/"));
    return cut > 0 ? text.slice(0, cut) : "";
  };
  const joinPath = (dir, name) => (dir ? dir + "\\" + name : name);
  const basename = (value) => {
    const text = String(value || "").replace(/[\\/]+$/, "");
    if (!text) return "";
    const parts = text.split(/[\\/]/);
    return parts[parts.length - 1] || "";
  };
  const store = {
    get(key, fallback) {
      try {
        const raw = localStorage.getItem(key);
        return raw == null ? fallback : JSON.parse(raw);
      } catch (_) { return fallback; }
    },
    set(key, value) {
      try { localStorage.setItem(key, JSON.stringify(value)); } catch (_) { /* ignore */ }
    },
  };

  const S = {
    mode: "b",
    currentStep: "open",
    epoch: 0,
    bundle: null,
    passport: "",
    passportInspect: null,
    passportAttach: null,
    passportContextPreview: null,
    passportContextPreviewKey: "",
    passportContextDisclosure: null,
    attachDestination: null,
    plan: null,
    report: null,
    reportPath: "",
    workspace: "",
    guard: null,
    preview: null,
    previewId: "",
    exportInfo: null,
    exportPath: "",
    busy: 0,
    indexes: null,
    activeRuleId: "",
    activeFilter: "all",
    steps: new Set(),
    health: null,
    sourcesDetect: null,
    giveStep: "source",
    giveSentence: "",
    acceptance: { workspace: null, first: null },
    historyView: null,
    historyScroll: 0,
    recentRecords: [],
    recentModel: null,
    recentLoading: false,
    recentLoadedAt: 0,
    traeGuide: { data: null, busy: false, scanTimer: null },
    detach: {
      source: "claude",
      traeMode: "collected",
      traeTimer: null,
      env: { claude: null, codex: null, legacy: null, trae: null, cursor: null, antigravity: null },
      sessions: { claude: [], codex: [], trae: [], cursor: [], antigravity: [] },
      showHidden: { claude: false, codex: false, cursor: false, antigravity: false },
      selected: [],
      jobId: "",
      job: null,
      pollTimer: null,
      elapsedTimer: null,
      discoverTimer: null,
      startedAt: 0,
      running: false,
    },
  };

  const DECISIONS = {
    existing: { label: "现场一致", cls: "ok" },
    worktree: { label: "可隔离恢复", cls: "info" },
    existing_progress: { label: "已有接手进度", cls: "warn" },
    blocked_existing: { label: "已有目录归属不清", cls: "bad" },
    wrong_repository: { label: "选错仓库", cls: "bad" },
    baseline_missing: { label: "缺少基线提交", cls: "bad" },
    not_git_repo: { label: "不是 Git 仓库", cls: "bad" },
    workspace_root_inside_repo: { label: "工作区根在仓库内", cls: "bad" },
    bad_workspace_root: { label: "工作区根不可用", cls: "bad" },
    error: { label: "无法检查接手条件", cls: "bad" },
  };

  class ApiError extends Error {
    constructor(message, info) {
      super(message || "后端请求失败");
      this.code = (info || {}).code || "error";
      this.detail = (info || {}).detail || "";
    }
  }

  async function api(action, body, method) {
    const response = await fetch("/api/" + action, {
      method: method || "POST",
      headers: { "Content-Type": "application/json", "X-AT-Token": TOKEN },
      body: method === "GET" ? undefined : JSON.stringify(body || {}),
      cache: "no-store",
    });
    let payload = null;
    try {
      payload = await response.json();
    } catch (_) {
      throw new ApiError("本地后端返回了非 JSON 响应（HTTP " + response.status + "）。");
    }
    if (!response.ok || !payload.ok) {
      const info = payload.error || {};
      throw new ApiError(info.message || ("HTTP " + response.status), info);
    }
    return payload.data;
  }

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
    toast.timer = setTimeout(() => node.classList.remove("show"), 2200);
  }

  async function copyText(text, label) {
    const value = String(text == null ? "" : text);
    try {
      await navigator.clipboard.writeText(value);
    } catch (_) {
      const box = document.createElement("textarea");
      box.value = value;
      box.style.position = "fixed";
      box.style.opacity = "0";
      document.body.appendChild(box);
      box.select();
      try { document.execCommand("copy"); } catch (_) { /* ignore */ }
      box.remove();
    }
    toast((label || "内容") + "已复制");
  }

  function showBusy(text) {
    S.busy += 1;
    $("busy-text").textContent = text || "后端处理中…";
    $("busy").hidden = false;
  }

  function hideBusy() {
    S.busy = Math.max(0, S.busy - 1);
    if (!S.busy) $("busy").hidden = true;
  }

  async function withBusy(text, fn) {
    showBusy(text);
    try {
      return await fn();
    } finally {
      hideBusy();
    }
  }

  function setPill(node, cls, text) {
    node.className = "pill " + cls;
    node.textContent = text;
  }

  function showError(node, message, detail) {
    node.hidden = false;
    node.innerHTML = `<b>${esc(message)}</b>${detail ? `<div class="hint" style="margin-top:5px">${esc(detail)}</div>` : ""}`;
  }

  function hideError(node) {
    node.hidden = true;
    node.textContent = "";
  }

  function keysGrid(target, rows) {
    target.innerHTML = rows.map(([key, value]) => `<div class="kv"><span>${esc(key)}</span><b class="mono">${esc(value)}</b></div>`).join("");
  }

  function chips(target, values, emptyText) {
    if (!values || !values.length) {
      target.innerHTML = `<span class="hint">${esc(emptyText || "无")}</span>`;
      return;
    }
    target.innerHTML = values.map((value) => `<span class="chip">${esc(value)}</span>`).join("");
  }

  // ------------------------------------------------------------------
  // navigation
  // ------------------------------------------------------------------
  const STEP_NAMES = { open: "选择交接包", card: "查看交接内容", repo: "关联代码项目", continue: "继续接手", accept: "验收与记录" };
  const STEP_ORDER = ["open", "card", "repo", "continue", "accept"];

  function updateStepVisibility() {
    const activeIndex = STEP_ORDER.indexOf(S.currentStep || "open");
    document.querySelectorAll("#b-steps .step").forEach((button) => {
      const index = STEP_ORDER.indexOf(button.dataset.step);
      const prevDone = index === 0 || S.steps.has(STEP_ORDER[index - 1]);
      button.classList.toggle("revealed", index <= activeIndex || (index === activeIndex + 1 && prevDone));
    });
  }

  function markStep(name) {
    S.steps.add(name);
    document.querySelectorAll("#b-steps .step").forEach((button) => {
      button.classList.toggle("done", S.steps.has(button.dataset.step));
    });
    updateStepVisibility();
  }

  function showStep(name) {
    if (S.mode !== "b") return;
    if (!STEP_NAMES[name]) name = "open";
    S.currentStep = name;
    document.querySelectorAll(".panel").forEach((panel) => panel.classList.remove("active"));
    const panel = $("panel-" + name);
    if (panel) panel.classList.add("active");
    document.querySelectorAll("#b-steps .step").forEach((button) => {
      button.classList.toggle("active", button.dataset.step === name);
      button.classList.toggle("done", S.steps.has(button.dataset.step));
    });
    updateStepVisibility();
    $("crumb").textContent = STEP_NAMES[name] || "";
    document.querySelector(".main").scrollTop = 0;
    if (name === "repo") guessRepoPath();
    if (name === "card" && S.bundle) markStep("card");
  }

  function guessRepoPath() {
    const input = $("repo-path");
    if (!input || input.value.trim()) return;
    const candidates = [
      S.plan && S.plan.repo && S.plan.repo.path,
      S.report && S.report.identity && S.report.identity.repo_path,
      S.bundle && S.bundle.handoff && S.bundle.handoff.project && S.bundle.handoff.project.repo_path,
      S.bundle && S.bundle.summary && S.bundle.summary.repo_path,
    ];
    const hit = candidates.find((value) => typeof value === "string" && value.trim());
    if (hit) input.value = hit;
  }

  function rememberHistoryScroll() {
    if (S.mode === "history" && S.historyView) {
      const value = S.historyView.getScrollTop();
      if (value != null) S.historyScroll = value;
    }
  }

  const CONSOLE_RAIL_IDS = {
    sessions: "rail-sessions-link",
    memory: "rail-memory-link",
    settings: "rail-settings-link",
  };
  const CONSOLE_PAGE_TITLES = {
    sessions: "会话中心",
    memory: "开发记忆",
    settings: "设置",
    give: "交出项目",
    receive: "接手项目",
  };

  function clearRailActive() {
    if ($("btn-home")) $("btn-home").classList.remove("on");
    ["rail-history-link", "rail-sessions-link", "rail-memory-link", "rail-settings-link"].forEach((id) => {
      if ($(id)) $(id).classList.remove("on");
    });
    document.querySelectorAll("#mode-tabs button[data-mode]").forEach((button) => {
      button.classList.remove("on");
    });
    document.body.classList.remove("console-embed-active");
  }

  function openConsolePage(page, options) {
    options = options || {};
    if (!CONSOLE_PAGE_TITLES[page]) page = "sessions";
    if (S.mode !== page) rememberHistoryScroll();
    S.mode = page;
    clearRailActive();
    if (CONSOLE_RAIL_IDS[page] && $(CONSOLE_RAIL_IDS[page])) {
      $(CONSOLE_RAIL_IDS[page]).classList.add("on");
    } else if (page === "give" || page === "receive") {
      const modeButton = document.querySelector('#mode-tabs button[data-mode="' + (page === "give" ? "a" : "b") + '"]');
      if (modeButton) modeButton.classList.add("on");
    }
    $("btn-home-top").hidden = false;
    $("btn-home-top").textContent = "← 返回工作台";
    $("b-steps").hidden = true;
    $("a-steps").hidden = true;
    document.querySelectorAll(".panel").forEach((panel) => panel.classList.remove("active"));
    const panel = $("panel-console");
    if (panel) panel.classList.add("active");
    document.body.classList.add("console-embed-active");
    $("crumb").textContent = CONSOLE_PAGE_TITLES[page];
    const main = document.querySelector(".main");
    if (main) main.scrollTop = 0;
    const frames = document.querySelectorAll("#panel-console .console-embed-frame");
    let target = null;
    frames.forEach((frame) => {
      const isTarget = frame.dataset.consolePage === page;
      frame.classList.toggle("active", isTarget);
      if (isTarget) target = frame;
    });
    if (!target) return;
    const baseSrc = target.dataset.consoleSrc || "";
    const extra = options.extraParams || {};
    const extraKeys = Object.keys(extra).filter((key) => extra[key] !== undefined && extra[key] !== null && String(extra[key]) !== "");
    const currentSrc = target.getAttribute("src") || "";
    const needReload = options.forceReload === true || !target.dataset.loaded || !currentSrc || currentSrc === "about:blank";
    const applyAnchor = () => {
      if (!options.anchor) return;
      try {
        const doc = target.contentDocument;
        const el = doc && doc.getElementById(options.anchor);
        if (el && el.scrollIntoView) el.scrollIntoView({ block: "start" });
      } catch (_) { /* same-origin expected */ }
    };
    const applyImportHint = () => {
      if (!options.importHint) return;
      try {
        const doc = target.contentDocument;
        const hint = doc && doc.getElementById("import-hint");
        if (hint) hint.textContent = options.importHint;
      } catch (_) { /* ignore */ }
    };
    if (needReload) {
      let url = baseSrc;
      if (page === "sessions" && extraKeys.length) {
        const hashIdx = url.indexOf("#");
        const hash = hashIdx >= 0 ? url.slice(hashIdx) : "";
        const base = hashIdx >= 0 ? url.slice(0, hashIdx) : url;
        const sep = base.includes("?") ? "&" : "?";
        url = base + sep + extraKeys.map((key) => encodeURIComponent(key) + "=" + encodeURIComponent(extra[key])).join("&") + hash;
      }
      target.dataset.loaded = "1";
      target.addEventListener("load", () => {
        applyAnchor();
        applyImportHint();
      }, { once: true });
      target.src = url;
    } else {
      applyAnchor();
      applyImportHint();
    }
  }

  function showHome() {
    const previousMode = S.mode;
    if (S.mode === "home" && $("panel-choose") && $("panel-choose").classList.contains("active")) {
      const mainNode = document.querySelector(".main");
      if (mainNode) mainNode.scrollTop = 0;
      return;
    }
    rememberHistoryScroll();
    S.mode = "home";
    $("btn-home-top").hidden = true;
    clearRailActive();
    if ($("btn-home")) $("btn-home").classList.add("on");
    $("b-steps").hidden = true;
    $("a-steps").hidden = true;
    document.querySelectorAll(".panel").forEach((panel) => panel.classList.remove("active"));
    $("panel-choose").classList.add("active");
    $("crumb").textContent = "工作台";
    document.querySelector(".main").scrollTop = 0;
    if (previousMode === "history" && S.recentModel && window.ATHistoryView) {
      window.ATHistoryView.renderRecent($("recent-list"), S.recentModel, {
        max: 3,
        emptyText: "还没有交接记录。完成一次交出或接手后，记录会显示在这里。",
        onOpen: showHistory,
      });
    } else {
      loadRecentHandoffs(previousMode === "a" || previousMode === "b");
    }
  }

  function setMode(mode) {
    rememberHistoryScroll();
    S.mode = mode;
    $("btn-home-top").hidden = false;
    $("btn-home-top").textContent = "← 返回选择";
    clearRailActive();
    document.querySelectorAll("#mode-tabs button").forEach((button) => {
      button.classList.toggle("on", button.dataset.mode === mode);
    });
    $("b-steps").hidden = mode !== "b";
    $("a-steps").hidden = mode !== "a";
    if (mode === "b") {
      showStep(S.currentStep || "open");
      updateStatus();
    } else {
      document.querySelectorAll(".panel").forEach((panel) => panel.classList.remove("active"));
      $("panel-send").classList.add("active");
      $("crumb").textContent = "交出项目";
      showGiveStep(S.giveStep || "source");
      document.querySelector(".main").scrollTop = 0;
    }
  }

  function showGiveStep(step) {
    // S7-8: “我交出”已收敛为单一流程；保留函数兼容旧调用，但不再切换预览/打包。
    S.giveStep = "source";
    ["give-source", "give-preview", "give-pack"].forEach((id) => {
      const node = $(id);
      if (node) node.hidden = false;
    });
  }

  function goImportSession(path) {
    openConsolePage("sessions", {
      forceReload: true,
      extraParams: path ? { view: "import", import_path: path } : { view: "import" },
      importHint: path ? "已填入记录中的导入文件路径" : "",
    });
  }

  function ensureHistoryView() {
    if (S.historyView) return S.historyView;
    if (!window.ATHistoryView) return null;
    const root = $("host-history-root");
    if (!root) return null;
    S.historyView = window.ATHistoryView.create({
      root: root,
      api: api,
      scrollEl: document.querySelector(".main"),
      onToast: toast,
      onBack: showHome,
      onFillImport: goImportSession,
    });
    return S.historyView;
  }

  function showHistory() {
    if (S.mode !== "history") rememberHistoryScroll();
    if (S.mode === "history") {
      // Already visible: only restore scroll, do not reset state or resend requests.
      if (S.historyView) S.historyView.restoreScrollTop(S.historyScroll);
      return;
    }
    S.mode = "history";
    $("btn-home-top").hidden = false;
    $("btn-home-top").textContent = "← 返回工作台";
    clearRailActive();
    if ($("rail-history-link")) $("rail-history-link").classList.add("on");
    $("b-steps").hidden = true;
    $("a-steps").hidden = true;
    document.querySelectorAll(".panel").forEach((panel) => panel.classList.remove("active"));
    const panel = $("panel-history");
    if (panel) panel.classList.add("active");
    $("crumb").textContent = "交接记录";
    const main = document.querySelector(".main");
    if (main) main.scrollTop = S.historyScroll || 0;
    const view = ensureHistoryView();
    if (!view) {
      const root = $("host-history-root");
      if (root) root.innerHTML = '<div class="empty">交接记录视图未加载，请刷新页面重试。</div>';
      return;
    }
    if (view.isLoaded()) {
      view.render();
      window.requestAnimationFrame(() => view.restoreScrollTop(S.historyScroll));
      view.load();
    } else {
      view.load();
    }
  }

  async function loadRecentHandoffs(force) {
    if (!window.ATHistoryView) return;
    if (S.recentLoading) return;
    if (!force && S.recentLoadedAt && Date.now() - S.recentLoadedAt < 1500) return;
    const container = $("recent-list");
    if (!container) return;
    S.recentLoading = true;
    try {
      const payload = await window.ATHistoryView.fetchAll(api, null);
      const model = window.ATHistoryView.buildModel(payload);
      model.errors = payload.errors || {};
      S.recentRecords = model.records || [];
      S.recentModel = model;
      S.recentLoadedAt = Date.now();
      if (!S.recentRecords.length && payload.errors && (payload.errors.transfers || payload.errors.activity)) {
        container.innerHTML = '<span class="hint">读取交接记录失败，请在“交接记录”中重试。</span>';
        return;
      }
      window.ATHistoryView.renderRecent(container, model, {
        max: 3,
        emptyText: "还没有交接记录。完成一次交出或接手后，记录会显示在这里。",
        onOpen: showHistory,
      });
    } catch (err) {
      if (!S.recentRecords.length) {
        container.innerHTML = '<span class="hint">读取交接记录失败，请在“交接记录”中重试。</span>';
      }
    } finally {
      S.recentLoading = false;
    }
  }

  function updateStatus() {
    const pill = $("status-pill");
    const trae = S.health && S.health.trae;
    if (!S.health) {
      setPill(pill, "bad", "后端未连接");
      return;
    }
    if (trae && !trae.exe) {
      setPill(pill, "warn", "TRAE 未找到");
      return;
    }
    if (S.report) {
      const repeat = S.report.repeat === true;
      setPill(pill, "ok", (repeat ? "已有接手进度" : "已接收") + " · " + ((S.report.scene || {}).decision || ""));
      return;
    }
    if (S.plan) {
      const info = DECISIONS[S.plan.decision] || DECISIONS.error;
      setPill(pill, info.cls === "ok" ? "ok" : info.cls, "检查接手条件：" + info.label);
      return;
    }
    if (S.passportInspect) {
      setPill(pill, "info", "交接包已检查 · " + (S.passportInspect.source_kind || "agent"));
      return;
    }
    if (S.bundle) {
      setPill(pill, "info", "交接包通过检查 · 待关联代码项目");
      return;
    }
    setPill(pill, "neutral", "待选择");
  }

  // ------------------------------------------------------------------
  // landing + source detection (S7-1)
  // ------------------------------------------------------------------
  function fmtRelative(value) {
    if (!value) return "时间未知";
    const time = Date.parse(value);
    if (!Number.isFinite(time)) return fmtTime(value);
    const minutes = Math.max(0, Math.round((Date.now() - time) / 60000));
    if (minutes < 60) return minutes + " 分钟前";
    const hours = Math.round(minutes / 60);
    if (hours < 48) return hours + " 小时前";
    return Math.round(hours / 24) + " 天前";
  }

  function startGive(source) {
    setMode("a");
    showGiveStep("source");
    if (source) setDetachSource(source);
    document.querySelector(".main").scrollTop = 0;
  }

  function detachHomeInputId(source) {
    return {
      claude: "detach-claude-home",
      codex: "detach-codex-home",
      cursor: "detach-cursor-home",
      antigravity: "detach-antigravity-home",
    }[source] || "";
  }

  function detachNoisySource(source) {
    return source === "codex" || source === "cursor" || source === "antigravity";
  }

  function updateDetachFilterBadge(source) {
    const badge = $("detach-filter-badge");
    if (!badge) return;
    const active = source || (S.detach && S.detach.source) || "";
    if (!detachNoisySource(active)) {
      badge.hidden = true;
      badge.textContent = "";
      return;
    }
    const envData = (S.detach.env && S.detach.env[active]) || {};
    const rows = envData.sessions || (S.detach.sessions && S.detach.sessions[active]) || [];
    const hidden = rows.filter((item) => item.visible === false).length;
    if (!hidden) {
      badge.hidden = true;
      badge.textContent = "";
      return;
    }
    const showHidden = !!(S.detach.showHidden && S.detach.showHidden[active]);
    badge.hidden = false;
    badge.textContent = showHidden
      ? `已显示全部 · 含 ${hidden} 条后台子代理`
      : `已过滤 ${hidden} 条后台子代理`;
  }

  function revealManualSource(source) {
    if (source === "claude") {
      $("claude-home-wrap").hidden = false;
      $("detach-claude-home").focus();
    } else if (source === "codex") {
      $("codex-home-wrap").hidden = false;
      $("detach-codex-home").focus();
    } else if (source === "cursor") {
      $("cursor-home-wrap").hidden = false;
      $("detach-cursor-home").focus();
    } else if (source === "antigravity") {
      $("antigravity-home-wrap").hidden = false;
      $("detach-antigravity-home").focus();
    } else if (source === "trae") {
      $("detach-trae").hidden = false;
    }
    startGive(source === "trae" ? "trae" : source);
  }

  function useDetectedSource(row) {
    if (row.source === "trae") {
      startGive("trae");
      return;
    }
    const input = $(detachHomeInputId(row.source));
    if (input) {
      const value = row.source === "cursor"
        ? (row.cursor_home || row.path || "")
        : (row.source === "antigravity" ? (row.antigravity_home || row.path || "") : (row.path || ""));
      if (value) input.value = value;
    }
    if (row.source === "cursor" && $("detach-cursor-cli-home") && row.cursor_cli_home) {
      $("detach-cursor-cli-home").value = row.cursor_cli_home;
    }
    S.detach.env[row.source] = null;
    startGive(row.source);
  }

  function renderDetectList(data) {
    const box = $("detect-list");
    if (!box) return;
    const rows = data.sources || [];
    box.innerHTML = rows.map((row) => {
      const found = row.found === true;
      const count = row.sessions == null ? "" : `${row.sessions} 个会话`;
      const latest = row.latest ? `${count ? " · " : ""}最近 ${fmtRelative(row.latest)}` : "";
      const meta = found ? `${count}${latest}` || "已检测到" : "未检测到";
      const action = found
        ? `<button class="link-btn detect-use" type="button" data-source="${esc(row.source)}" title="用这个来源交出">使用</button>`
        : `<button class="link-btn detect-manual" type="button" data-source="${esc(row.source)}">指定</button>`;
      return `<div class="detect-row ${found ? "found" : "missing"}" title="${found ? "已找到真实本地数据" : "没有自动找到本机数据"}">` +
        `<span class="body"><span class="detect-name">${esc(row.label)}</span><span class="detect-meta">${esc(meta)}</span></span>${action}</div>`;
    }).join("");
    box.querySelectorAll(".detect-use").forEach((button) => {
      button.addEventListener("click", () => {
        const row = rows.find((item) => item.source === button.dataset.source);
        if (row) useDetectedSource(row);
      });
    });
    box.querySelectorAll(".detect-manual").forEach((button) => {
      button.addEventListener("click", () => revealManualSource(button.dataset.source));
    });
  }

  function applyDetectionDefaults(data) {
    const out = ((data.defaults || {}).detach_out || "").trim();
    if (out && !$("detach-out").value.trim()) $("detach-out").value = out;
    syncGiveSaveSummary();
    $("detach-out-wrap").hidden = false;
    const line = $("detach-out-line");
    if (line) line.hidden = true;
    (data.sources || []).forEach((row) => {
      const lineMap = {
        claude: "claude-detect-line",
        codex: "codex-detect-line",
        cursor: "cursor-detect-line",
        antigravity: "antigravity-detect-line",
      };
      const lineId = lineMap[row.source] || "";
      const line = lineId ? $(lineId) : null;
      if (!line) return;
      line.hidden = false;
      if (row.found) {
        const detailText = row.detail ? String(row.detail).trim() : "";
        const detailTip = detailText ? `<span class="help-tip" title="${esc(detailText)}">?</span>` : "";
        const count = row.sessions == null ? "" : `<span class="detect-count">· ${esc(String(row.sessions))} 个会话</span>`;
        const pathHtml = row.path ? `<code class="detect-path" title="${esc(row.path)}">${esc(row.path)}</code>` : "";
        line.innerHTML = `<span class="detect-main"><span class="ok-mark">✓</span> 已找到 ${esc(row.label)}${count}${detailTip}</span>${pathHtml}`;
        if (S.enhanceHelpTips) S.enhanceHelpTips(line);
        const input = $(detachHomeInputId(row.source));
        if (input) {
          const value = row.source === "cursor"
            ? (row.cursor_home || row.path || "")
            : (row.source === "antigravity" ? (row.antigravity_home || row.path || "") : (row.path || ""));
          if (value && !input.value.trim()) input.value = value;
        }
        if (row.source === "cursor" && $("detach-cursor-cli-home") && row.cursor_cli_home && !$("detach-cursor-cli-home").value.trim()) {
          $("detach-cursor-cli-home").value = row.cursor_cli_home;
        }
      } else {
        line.innerHTML = `<span class="detect-main">没有自动找到 ${esc(row.label)} ` +
          `<button class="link-btn" type="button" data-manual="${esc(row.source)}">手动指定目录</button></span>`;
        line.querySelector("[data-manual]").addEventListener("click", () => revealManualSource(row.source));
      }
    });
  }

  async function loadSourcesDetect() {
    try {
      const data = await api("sources/detect", {});
      S.sourcesDetect = data;
      renderDetectList(data);
      applyDetectionDefaults(data);
    } catch (error) {
      $("detect-list").innerHTML = `<span class="hint">探测失败：${esc(error.message)}</span>`;
      $("detach-out-wrap").hidden = false;
    }
  }

  // ------------------------------------------------------------------
  // bundle
  // ------------------------------------------------------------------
  function clearBundleUI() {
    if ($("bundle-card")) $("bundle-card").hidden = true;
    if ($("bundle-error")) $("bundle-error").hidden = true;
    if ($("bundle-path-line")) $("bundle-path-line").hidden = true;
    $("card-body").hidden = true;
    $("card-empty").hidden = false;
    setPill($("card-source"), "neutral", "未打开");
    $("task-card").innerHTML = "";
    $("git-card").innerHTML = "";
    $("source-card").innerHTML = "";
    $("frozen-card").innerHTML = "";
    $("rule-list").innerHTML = "";
    $("rule-count").textContent = "";
    $("evidence-pane").innerHTML = '<div class="empty">选择左侧规则查看证据原文。</div>';
    $("project-name").textContent = "尚未选择交接包";
    $("project-route").textContent = "交接包";
    $("project-baseline").textContent = "—";
    $("rail-sha").textContent = "SHA-256 —";
    $("open-sha").textContent = "尚未选择";
    $("open-sub").textContent = "交接包";
  }

  function clearMissingPanel() {
    $("continue-missing-panel").hidden = true;
    $("continue-missing-list").innerHTML = "";
    $("continue-missing-count").textContent = "—";
  }

  function clearReceiveUI() {
    S.plan = null;
    S.report = null;
    S.reportPath = "";
    S.workspace = "";
    S.guard = null;
    S.acceptance = { workspace: null, first: null };
    clearMissingPanel();
    $("plan-card").hidden = true;
    $("repo-error").hidden = true;
    $("btn-continue").hidden = true;
    $("btn-apply").hidden = true;
    $("apply-result").hidden = true;
    $("apply-output").hidden = true;
    $("continue-body").hidden = true;
    $("continue-empty").hidden = false;
    $("btn-open-trae").disabled = true;
    $("btn-open-trae").textContent = "用 TRAE 打开";
    $("btn-run-workspace").disabled = true;
    $("btn-run-first").disabled = true;
    $("workspace-check-hint").textContent = "先完成恢复或继续接手。";
    $("first-commit-hint").textContent = "先完成恢复并填入提交 SHA。";
    $("workspace-check-pill").className = "pill neutral";
    $("workspace-check-pill").textContent = "未运行";
    $("first-commit-pill").className = "pill neutral";
    $("first-commit-pill").textContent = "未运行";
    $("workspace-check-result").hidden = true;
    $("first-commit-result").hidden = true;
    $("material-card").hidden = true;
    updateStatus();
  }

  function markdownIndexes(handoff) {
    const messageIndex = {};
    const sessionIndex = {};
    const sourceIndex = {};
    for (const source of handoff.source_and_scope.sources) {
      sourceIndex[source.source_id] = source;
      for (const session of source.sessions) {
        sessionIndex[source.source_id + "::" + session.session_id] = session;
        for (const message of session.messages) {
          messageIndex[source.source_id + "::" + session.session_id + "::" + message.message_id] = message;
        }
      }
    }
    const ruleById = {};
    for (const rule of handoff.rules) ruleById[rule.rule_id] = rule;
    return { messageIndex, sessionIndex, sourceIndex, ruleById };
  }

  function clearPassportUI() {
    S.passport = "";
    S.passportInspect = null;
    S.passportAttach = null;
    $("passport-path-line").hidden = true;
    $("passport-error").hidden = true;
    $("passport-inspect-card").hidden = true;
    $("passport-attach-card").hidden = true;
    $("passport-result-card").hidden = true;
    $("passport-attach-error").hidden = true;
    $("passport-plain-summary").textContent = "";
    $("passport-facts").innerHTML = "";
    $("passport-fidelity").innerHTML = "";
    $("passport-missing").hidden = true;
    $("passport-technical-facts").innerHTML = "";
    $("passport-technical-missing").innerHTML = "";
    $("passport-result-facts").innerHTML = "";
    $("passport-env-bar").hidden = true;
    $("passport-env-missing").innerHTML = "";
    $("passport-env-fix-row").hidden = true;
    $("passport-env-fix").textContent = "";
    $("passport-env-hint").textContent = "";
    $("continue-env-bar").hidden = true;
    $("continue-env-missing").innerHTML = "";
    $("continue-env-fix-row").hidden = true;
    $("continue-env-fix").textContent = "";
    $("continue-env-hint").textContent = "";
    $("passport-result-warnings").hidden = true;
    $("passport-result-paths").hidden = true;
    $("passport-mcp-actions").hidden = true;
    $("passport-mcp-hint").textContent = "";
    setPill($("passport-pill"), "neutral", "未选择");
    setPill($("passport-pill-state"), "neutral", "—");
    setPill($("passport-attach-pill"), "neutral", "未接上");
    setPill($("passport-result-pill"), "info", "—");
    $("btn-passport-attach").disabled = false;
    S.passportFlowStep = "import";
    updatePassportFlowView();
    ["passport-detail-drawer", "passport-history-drawer"].forEach((id) => {
      const node = $(id);
      if (node) node.hidden = true;
    });
    if (!S.report) {
      clearMissingPanel();
      $("continue-empty").hidden = false;
      $("continue-body").hidden = true;
    }
    updateStatus();
  }

  function updatePassportFlowView() {
    const step = S.passportFlowStep || "import";
    const previousStep = S._passportFlowViewStep;
    S._passportFlowViewStep = step;
    const views = {
      import: $("passport-step-import"),
      config: $("passport-step-config"),
      result: $("passport-step-result"),
    };
    Object.keys(views).forEach((key) => {
      const node = views[key];
      if (!node) return;
      const active = key === step;
      node.hidden = !active;
      node.classList.toggle("active", active);
    });
    const order = ["import", "config", "result"];
    const currentIndex = Math.max(0, order.indexOf(step));
    document.querySelectorAll("#passport-flow-steps .flow-step").forEach((node) => {
      const index = order.indexOf(node.dataset.flowStep);
      node.classList.toggle("on", node.dataset.flowStep === step);
      node.classList.toggle("done", index >= 0 && index < currentIndex);
    });
    if (S.mode === "b") {
      const crumb = $("crumb");
      if (crumb) crumb.textContent = { import: "导入交接包", config: "配置接手", result: "完成" }[step] || "接手项目";
    }
    const resumeRow = $("passport-resume-row");
    if (resumeRow) resumeRow.hidden = !(step === "import" && S.passport && S.passportInspect);
    if (step === "result" && S.passportAttach) updatePassportResultHero(S.passportAttach);
    if (previousStep && previousStep !== step) {
      const main = document.querySelector(".main");
      if (main) main.scrollTop = 0;
    }
  }

  function syncPassportTargetCards(target) {
    document.querySelectorAll("#passport-target-cards .target-card").forEach((card) => {
      const on = card.dataset.target === target;
      card.classList.toggle("on", on);
      card.setAttribute("aria-checked", on ? "true" : "false");
    });
  }

  function updatePassportResultHero(report) {
    const title = $("passport-result-hero-title");
    const sub = $("passport-result-hero-sub");
    if (!title || !sub) return;
    const target = report.target || "";
    const workspace = target === "trae_workspace" || target === "claude_workspace" || target === "cursor_workspace" || target === "antigravity_workspace";
    const codex = target === "codex_thread";
    const codexCreated = !!(report.native_session_created || (report.native_thread || {}).created);
    const plain = workspace && report.workspace_mode === "plain";
    const fileSnapshot = workspace && report.workspace_mode === "file_snapshot";
    let heading = "接手工作区已就绪";
    let subtitle = "在 TRAE 中打开工作区，按提示完成项目确认后新建会话。";
    if (codex) {
      heading = codexCreated ? "Codex 新线程已就绪" : "Codex 新线程未完成";
      subtitle = codexCreated
        ? "打开 Codex 桌面端，在列表中找到新线程即可继续开发。"
        : "请查看接手详情中的警告后重试。";
    } else if (target === "generic") {
      heading = "交接材料已导出";
      subtitle = "把输出目录中的上下文文件交给任意 Agent 读取即可。";
    } else if (plain) {
      heading = "旧版普通工作区已保留";
      subtitle = "这是仅含交接材料的旧版工作区，不作为项目打开。";
    } else if (target === "claude_workspace") {
      heading = "Claude 工作区已就绪";
      subtitle = "在 Claude 中打开工作区，新建会话即可继续开发。";
    } else if (target === "cursor_workspace") {
      heading = "Cursor 工作区已就绪";
      subtitle = fileSnapshot
        ? "已按完整项目快照复制隔离工作区（无 Git 基线）。在 Cursor 中打开工作区后新建对话继续开发；不会恢复原生聊天窗口。"
        : "在 Cursor 中打开工作区后新建对话继续开发；不会恢复原生聊天窗口。";
    } else if (target === "antigravity_workspace") {
      heading = "Antigravity 工作区已就绪";
      subtitle = fileSnapshot
        ? "已按完整项目快照复制隔离工作区（无 Git 基线）。在 Antigravity 中打开工作区后新建对话继续开发；不会恢复原生聊天窗口。"
        : "在 Antigravity 中打开工作区后新建对话继续开发；不会恢复原生聊天窗口。";
    } else if (target === "trae_workspace") {
      heading = "TRAE 工作区已就绪";
      subtitle = fileSnapshot
        ? "已按完整项目快照复制隔离工作区（无 Git 基线）。在 TRAE 中打开工作区，按提示完成项目确认后新建会话。"
        : "在 TRAE 中打开工作区，按提示完成项目确认后新建会话。";
    }
    title.textContent = heading;
    sub.textContent = subtitle;
    const summary = $("passport-result-summary");
    if (!summary) return;
    const plan = report.context_plan || {};
    const counts = plan.counts || {};
    const selected = Number(counts.selected_messages ?? 0);
    const archived = Number(counts.archived_records ?? 0);
    const toolRecords = Number(counts.tool_records ?? 0);
    const total = Number(counts.source_records ?? (selected + archived + toolRecords));
    let codeSentence = "已写入交接材料。";
    if (workspace) {
      codeSentence = plain ? "仅保留旧版普通工作区（不含项目源码）。" : "已恢复代码修改。";
      if (fileSnapshot) codeSentence = "已复制完整项目快照。";
    } else if (codex) {
      codeSentence = codexCreated ? "已新建 Codex 线程。" : "Codex 新线程尚未完成。";
    }
    let contextSentence = selected ? `新会话准备了 ${selected} 条对话原文` : "新会话未带入对话原文";
    if (total > 0) {
      contextSentence += `，全部 ${total} 条历史记录可搜索。`;
    } else if (plan.retrieval && plan.retrieval.history_index) {
      contextSentence += "，历史索引已准备好。";
    } else {
      contextSentence += "。";
    }
    const criticalWarnings = (Array.isArray(report.warnings) ? report.warnings : []).filter((code) => {
      const text = String(code || "");
      return /^(env_missing|git_restore_failed|runtime_git_missing|messages_missing|messages_partial|message_truncated|context_missing|hooks_failed|mcp_error|open_failed|native_session_failed|claude.*failed|trae.*failed|cursor.*failed|antigravity.*failed)/i.test(text);
    });
    const warningCount = criticalWarnings.length;
    summary.innerHTML =
      `<div class="result-lead">${esc(codeSentence + contextSentence)}</div>` +
      (warningCount
        ? `<div class="result-attention">需要处理 ${warningCount} 项，见“接手详情”。</div>`
        : "");
  }

  function applyLegacyBundle(data) {
    S.bundle = data;
    S.indexes = markdownIndexes(data.handoff);
    S.activeRuleId = S.indexes.ruleById["R-009"] ? "R-009" : ((data.handoff.rules.find((rule) => rule.status === "active") || data.handoff.rules[0] || {}).rule_id || "");
    S.activeFilter = "all";
    renderBundle(data);
    renderCard(data.handoff);
    markStep("open");
    $("project-name").textContent = data.summary.project;
    $("project-route").textContent = "旧格式项目包 · " + (data.handoff.source_and_scope.project.project_key || "Codex → TRAE");
    $("project-baseline").textContent = "baseline " + data.summary.baseline_short;
    $("rail-sha").textContent = "SHA-256 " + data.summary.sha256.slice(0, 16) + "…";
    S.currentStep = "open";
    updateStatus();
  }

  async function openBundle(path) {
    if (S.busy) return;
    const my = ++S.epoch;
    clearBundleUI();
    clearPassportUI();
    clearReceiveUI();
    $("bundle-path-line").hidden = true;
    $("demo-note").hidden = true;
    S.isDemo = false;
    hideError($("bundle-error"));
    try {
      const data = await withBusy("后端只读验包中…", () => api("bundle/open", path ? { path } : {}));
      if (my !== S.epoch) return;
      applyLegacyBundle(data);
      toast("legacy 项目包已由后端校验通过");
    } catch (error) {
      if (my !== S.epoch) return;
      if (error.code === "cancelled") {
        toast("已取消选择");
        return;
      }
      showError($("bundle-error"), error.message, error.detail);
      setPill($("status-pill"), "bad", "验包失败");
      $("open-sha").textContent = "未通过";
      $("open-sub").textContent = error.code || "invalid_bundle";
    }
  }

  async function runDemo() {
    if (S.busy) return;
    const my = ++S.epoch;
    hideError($("demo-error"));
    clearBundleUI();
    clearPassportUI();
    clearReceiveUI();
    try {
      const data = await withBusy("正在准备示例交接包和示例项目…", () => api("demo/prepare", {}));
      if (my !== S.epoch) return;
      S.passport = data.passport;
      S.passportInspect = data.inspect || {};
      S.passportAttach = null;
      renderPassport();
      $("passport-repo").value = data.repo || "";
      $("passport-root").value = data.workspace_root || "";
      if ($("passport-target").value === "generic") $("passport-target").value = "trae_workspace";
      togglePassportTarget();
      markStep("open");
      toast("示例交接包已载入；示例项目目录已填好，请选择目标后点击接上 Agent");
      const attachCard = $("passport-attach-card");
      if (attachCard) attachCard.scrollIntoView({ block: "start", behavior: "smooth" });
      updateStatus();
    } catch (error) {
      if (my !== S.epoch) return;
      showError($("demo-error"), error.message, error.detail);
      setPill($("status-pill"), "bad", "示例载入失败");
      toast(error.message);
    }
  }

  function renderBundle(data) {
    const s = data.summary;
    $("bundle-path-line").hidden = false;
    $("bundle-path").textContent = s.path;
    $("open-sha").textContent = s.sha256;
    $("open-sub").textContent = fmtBytes(s.bytes) + " · " + s.handoff_id;
    $("bundle-card").hidden = false;
    setPill($("bundle-pill"), "ok", "后端校验通过");
    keysGrid($("bundle-facts"), [
      ["文件", s.path],
      ["SHA-256", s.sha256],
      ["字节", fmtBytes(s.bytes)],
      ["handoff_id", s.handoff_id],
      ["项目", s.project],
      ["当前任务", s.task],
      ["基线", s.baseline_short + " · " + s.baseline],
      ["根提交", s.root_commit_sha || "未记录"],
      ["快照指纹", s.snapshot_fingerprint],
      ["规则 / 会话", JSON.stringify(s.rule_counts) + " · " + JSON.stringify(s.sessions)],
      ["Git 现场", `暂存 ${s.staged_files} · 未暂存 ${s.unstaged_files} · 选中新文件 ${s.selected_new_files}`],
      ["冻结测试", (s.frozen_tests || []).join("、") || "无"],
      ["manifest", data.manifest.digest],
    ]);
    $("bundle-files").innerHTML =
      "<thead><tr><th>文件</th><th>角色</th><th>字节</th><th>SHA-256</th></tr></thead><tbody>" +
      data.files.map((row) => `<tr><td class="mono">${esc(row.path)}</td><td>${esc(row.role)}</td><td>${row.bytes}</td><td class="mono">${esc(row.sha256)}</td></tr>`).join("") +
      "</tbody>";
    $("bundle-next").innerHTML = `<b>下一步：</b>查看接手卡，然后选择接手的代码项目并检查接手条件。
      <div class="inline-actions"><button class="btn primary" id="btn-go-card" type="button">看接手卡</button>
      <button class="btn ghost" id="btn-go-repo" type="button">直接选择代码项目</button></div>`;
    $("btn-go-card").addEventListener("click", () => showStep("card"));
    $("btn-go-repo").addEventListener("click", () => showStep("repo"));
    $("btn-plan").disabled = !($("repo-path").value || "").trim();
    $("plan-hint").textContent = $("btn-plan").disabled ? "选择代码项目后即可检查接手条件。" : "检查过程只读，不创建、不删除、不重置。";
  }

  // ------------------------------------------------------------------
  // Agent Passport (phase 9 S7)
  // ------------------------------------------------------------------
  const FIDELITY_FIELDS = [
    ["identity", "身份"],
    ["messages", "对话"],
    ["tool_calls", "工具调用"],
    ["runtime_git", "代码现场"],
    ["runtime_env", "环境变量"],
    ["system_prompt", "系统提示词"],
    ["model", "模型"],
  ];

  function fidelityClass(value) {
    if (value === "source" || value === "full" || value === "known") return "ok";
    if (value === "names_only") return "info";
    return "warn";
  }

  function renderFidelity(fidelity) {
    $("passport-fidelity").innerHTML = FIDELITY_FIELDS.map(([key, label]) => {
      const value = (fidelity && fidelity[key]) || "missing";
      return `<div class="kv"><span>${esc(label)}</span><b><span class="pill ${fidelityClass(value)}" title="${esc(value)}">${esc(detachFidelityText(key, value))}</span></b></div>`;
    }).join("");
  }

  // 主流模型提供方与模型名（按 2026 年 12 月官方文档/发布信息整理）。
  const PASSPORT_PROVIDER_MODELS = [
    {
      value: "openai",
      label: "OpenAI",
      models: [
        ["gpt-6.3-astra", "GPT-6.3 Astra（最新旗舰）"],
        ["gpt-6.2-astra", "GPT-6.2 Astra"],
        ["gpt-6.2-sol", "GPT-6.2 Sol"],
      ],
    },
    {
      value: "anthropic",
      label: "Anthropic（Claude）",
      models: [
        ["claude-fable-5-2", "Claude Fable 5.2（最新旗舰）"],
        ["claude-opus-5-5", "Claude Opus 5.5（通用推荐）"],
        ["claude-sonnet-5-5", "Claude Sonnet 5.5（速度与智能平衡）"],
        ["claude-haiku-5-5", "Claude Haiku 5.5（高速低价）"],
        ["claude-mythos-5-2", "Claude Mythos 5.2（受限发布）"],
      ],
    },
    {
      value: "google",
      label: "Google（Gemini）",
      models: [
        ["gemini-helium", "Gemini Helium（最新发布，高速高并发）"],
        ["gemini-4-argon", "Gemini 4 Argon（旗舰推理）"],
        ["gemini-4-carbon", "Gemini 4 Carbon（前沿长程工程）"],
        ["gemini-4-neon", "Gemini 4 Neon（复杂编码与智能体）"],
        ["gemini-4-hydrogen", "Gemini 4 Hydrogen（上一代高速）"],
      ],
    },
    {
      value: "deepseek",
      label: "DeepSeek",
      models: [
        ["deepseek-flash", "DeepSeek-V4.1-Flash-1214（最新）"],
        ["deepseek-v4-pro", "DeepSeek-V4-Pro-0813"],
      ],
    },
    {
      value: "qwen",
      label: "阿里云通义千问（Qwen）",
      models: [
        ["qwen3.8-max", "Qwen3.8-Max（最新旗舰）"],
        ["qwen3.7-max", "Qwen3.7-Max"],
        ["qwen3.7-flash", "Qwen3.7-Flash"],
      ],
    },
    {
      value: "moonshot",
      label: "Moonshot AI（Kimi）",
      models: [
        ["kimi-k3.1-pro", "Kimi K3.1 Pro（最新旗舰）"],
        ["kimi-k3.1-pro-highspeed", "Kimi K3.1 Pro Highspeed"],
        ["kimi-k3", "Kimi K3"],
      ],
    },
    {
      value: "zhipu",
      label: "智谱 AI（GLM）",
      models: [
        ["glm-5.4", "GLM-5.4（最新旗舰）"],
        ["glm-5.3", "GLM-5.3"],
        ["glm-5", "GLM-5"],
      ],
    },
    {
      value: "xai",
      label: "xAI（Grok）",
      models: [
        ["grok-4.7", "Grok 4.7（最新旗舰）"],
        ["grok-4.3", "Grok 4.3"],
      ],
    },
    {
      value: "bytedance",
      label: "字节跳动豆包（Doubao）",
      models: [
        ["doubao-seed-2-2-turbo-261215", "Doubao-Seed-2.2-turbo（最新）"],
      ],
    },
    {
      value: "minimax",
      label: "MiniMax",
      models: [
        ["MiniMax-M2.5", "MiniMax-M2.5（最新旗舰）"],
        ["MiniMax-M2.5-highspeed", "MiniMax-M2.5 Highspeed"],
        ["MiniMax-M2.1", "MiniMax-M2.1"],
      ],
    },
  ];

  const SMART_PROVIDER_BASE_URLS = {
    openai: "https://api.openai.com/v1",
    deepseek: "https://api.deepseek.com/v1",
    qwen: "https://dashscope.aliyuncs.com/compatible-mode/v1",
    moonshot: "https://api.moonshot.cn/v1",
    zhipu: "https://open.bigmodel.cn/api/paas/v4",
    xai: "https://api.x.ai/v1",
    doubao: "https://ark.cn-beijing.volces.com/api/v3",
    minimax: "https://api.minimax.chat/v1",
  };

  function initPassportModelSelects() {
    const providerSelect = $("passport-target-provider");
    const modelSelect = $("passport-target-model");
    if (!providerSelect || !modelSelect) return;
    const options = '<option value="">不指定</option>' +
      PASSPORT_PROVIDER_MODELS.map((item) => `<option value="${esc(item.value)}">${esc(item.label)}</option>`).join("");
    providerSelect.innerHTML = options;
    populatePassportModels("");
    const smartProvider = $("passport-smart-provider");
    if (smartProvider) {
      smartProvider.innerHTML = '<option value="">自定义 / 不指定</option>' +
        PASSPORT_PROVIDER_MODELS.map((item) => `<option value="${esc(item.value)}">${esc(item.label)}</option>`).join("");
      populateSmartModels(smartProvider.value || "");
    }
  }

  function populatePassportModels(provider, selected) {
    const modelSelect = $("passport-target-model");
    if (!modelSelect) return;
    const group = PASSPORT_PROVIDER_MODELS.find((item) => item.value === provider);
    const models = group ? group.models : [];
    modelSelect.innerHTML = '<option value="">不指定</option>' +
      models.map(([value, label]) => `<option value="${esc(value)}">${esc(label)}</option>`).join("");
    modelSelect.disabled = !group;
    if (selected && models.some(([value]) => value === selected)) modelSelect.value = selected;
  }

  function populateSmartModels(provider, selected) {
    const modelSelect = $("passport-smart-model");
    if (!modelSelect) return;
    const group = PASSPORT_PROVIDER_MODELS.find((item) => item.value === provider);
    const models = group ? group.models : [];
    modelSelect.innerHTML = '<option value="">自定义 / 不指定</option>' +
      models.map(([value, label]) => `<option value="${esc(value)}">${esc(label)}</option>`).join("");
    modelSelect.disabled = !group;
    if (selected && models.some(([value]) => value === selected)) modelSelect.value = selected;
    const baseUrl = $("passport-model-base-url");
    if (baseUrl) {
      const suggested = SMART_PROVIDER_BASE_URLS[provider] || "";
      baseUrl.placeholder = suggested || "https://.../v1";
      if (suggested && !baseUrl.value.trim()) baseUrl.value = suggested;
    }
  }

  function passportSourceLabel(report) {
    const labels = { codex: "Codex", claude: "Claude Code", claude_workspace: "Claude Code", claude_code: "Claude Code", cursor: "Cursor", antigravity: "Antigravity", trae: "TRAE", legacy: "legacy 项目包", paste: "粘贴文本" };
    const host = report.source_host || {};
    const raw = host.product || host.tool || "";
    if (raw) {
      const key = String(raw).trim();
      if (labels[key.toLowerCase()]) return labels[key.toLowerCase()];
      if (/^[a-z]+$/.test(key)) return key.charAt(0).toUpperCase() + key.slice(1);
      return key;
    }
    const kind = String(report.source_kind || "").toLowerCase();
    return labels[kind] || report.source_kind || "未知来源";
  }

  function passportRuleStats(report) {
    const counts = report.rule_counts || {};
    const existingTotal = ["active", "superseded", "abandoned", "unresolved"].reduce(
      (sum, key) => sum + (Number(counts[key]) || 0),
      0
    );
    const derivedCounts = (report.derived_rules || {}).counts || {};
    const derivedRules = Number(derivedCounts.rule) || 0;
    const derivedDecisions = Number(derivedCounts.decision) || 0;
    const derivedTotal = Number(derivedCounts.total) || (derivedRules + derivedDecisions);
    return {
      counts,
      existingTotal,
      derivedRules,
      derivedDecisions,
      derivedTotal,
      total: existingTotal > 0 ? existingTotal : derivedTotal,
      source: existingTotal > 0 ? "existing" : (derivedTotal > 0 ? "derived" : "none"),
    };
  }

  function shortPassportTitle(text, limit) {
    const max = limit || 24;
    const cleaned = String(text || "").replace(/\s+/g, " ").trim();
    if (cleaned.length <= max) return cleaned;
    const firstClause = cleaned.split(/[。！？!?；;\n]/)[0].trim();
    if (firstClause && firstClause.length >= 6 && firstClause.length <= max) return firstClause;
    return cleaned.slice(0, max).trim() + "…";
  }

  function formatTokenAmount(value) {
    const n = Number(value);
    if (!n || n <= 0) return "—";
    if (n >= 1000) return (n / 1000).toFixed(1).replace(/\.0$/, "") + "k";
    return String(Math.round(n));
  }

  function openPassportTitleModal(title) {
    const modal = $("passport-title-modal");
    if (!modal) return;
    const body = $("passport-title-full");
    if (body) body.textContent = title || "";
    modal.hidden = false;
  }

  function closePassportTitleModal() {
    const modal = $("passport-title-modal");
    if (modal) modal.hidden = true;
  }

  function renderPassportMetrics(report) {
    const box = $("passport-metrics");
    if (!box) return;
    report = report || S.passportInspect || {};
    const metrics = report.metrics || {};
    const ctx = metrics.context || {};
    const rules = passportRuleStats(report);
    const denoise = metrics.denoise || {};
    const target = ($("passport-target") && $("passport-target").value) || "trae_workspace";

    let ctxValue = "—";
    let ctxDetail = "未记录对话原文";
    if (ctx.original_tokens && ctx.planned_tokens) {
      ctxValue = `${formatTokenAmount(ctx.original_tokens)} → ${formatTokenAmount(ctx.planned_tokens)}`;
      if (ctx.saved_percent && ctx.saved_percent > 0) {
        ctxDetail = `省 ${ctx.saved_percent}% · 预算 ${formatTokenAmount(ctx.budget_tokens)} tokens`;
      } else {
        ctxDetail = `原文较短 · 预算 ${formatTokenAmount(ctx.budget_tokens)} tokens`;
      }
    } else if (ctx.original_tokens) {
      ctxValue = formatTokenAmount(ctx.original_tokens);
      ctxDetail = "原文估算；预览后显示计划带入量";
    }

    let ruleValue = "未提取";
    let ruleDetail = "未命中明确约束句";
    if (rules.total > 0) {
      ruleValue = `${rules.total} 条`;
      if (rules.source === "derived") {
        ruleDetail = `规则 ${rules.derivedRules} · 决策 ${rules.derivedDecisions} · 对话提取`;
      } else {
        const active = Number(rules.counts.active) || 0;
        ruleDetail = `生效 ${active} 条 · 共 ${rules.total} 条`;
      }
    }

    const hidden = denoise.hidden_subagents;
    const secrets = Number(denoise.redacted_secrets) || 0;
    let denoiseValue = `脱敏 ${secrets} 处`;
    let denoiseDetail = "未记录后台子代理 · 检测到密钥才脱敏";
    if (hidden !== null && hidden !== undefined) {
      denoiseValue = `隐藏 ${hidden} 条`;
      denoiseDetail = `后台子代理 · 拦截 ${secrets} 处密钥`;
    } else if (secrets > 0) {
      denoiseDetail = `后台子代理未单独记录 · 拦截 ${secrets} 处密钥`;
    }

    let codeValue = "worktree";
    let codeDetail = "独立工作区 · 不改原项目";
    const hasRuntime = !!((metrics.code || {}).has_runtime_snapshot);
    if (target === "generic") {
      codeValue = "仅导出";
      codeDetail = "只写交接材料 · 不打开 Agent";
    } else if (target === "codex_thread") {
      codeValue = "新线程";
      codeDetail = "实验性注入 · 不修改原项目";
    } else if (!hasRuntime) {
      codeDetail = "需选真实项目目录 · 独立工作区";
    }

    const cards = [
      ["初始上下文", ctxValue, ctxDetail],
      ["规则 / 决策", ruleValue, ruleDetail],
      ["去噪 / 脱敏", denoiseValue, denoiseDetail],
      ["代码恢复", codeValue, codeDetail],
    ];
    box.innerHTML = cards.map(([k, v, d]) => `
      <div class="metric-card">
        <div class="metric-k">${esc(k)}</div>
        <div class="metric-v">${esc(v)}</div>
        <div class="metric-d">${esc(d)}</div>
      </div>`).join("");
  }

  function renderDerivedRules(report) {
    const fold = $("passport-rules-fold");
    const list = $("passport-derived-rules");
    const summary = $("passport-rules-summary");
    if (!fold || !list) return;
    const derived = report.derived_rules || {};
    const items = Array.isArray(derived.items) ? derived.items : [];
    if (!items.length) {
      fold.hidden = true;
      list.innerHTML = "";
      return;
    }
    fold.hidden = false;
    const stats = derived.counts || {};
    if (summary) {
      summary.textContent = `已提取的规则与决策（规则 ${stats.rule || 0} · 决策 ${stats.decision || 0}）`;
    }
    list.innerHTML = items.map((item) => {
      const kind = item.kind === "decision" ? "决策" : "规则";
      const evidence = (item.evidence && item.evidence[0]) || {};
      const where = [evidence.source, evidence.turn_id ? `第 ${evidence.ordinal != null ? evidence.ordinal : evidence.line} 条` : (evidence.line ? `第 ${evidence.line} 行` : "")]
        .filter(Boolean).join(" · ");
      return `<div class="derived-rule">
        <span class="rule-kind">${kind}</span>
        <div><span>${esc(item.text || "")}</span>${where ? `<small>${esc(where)}</small>` : ""}</div>
      </div>`;
    }).join("");
  }

  function passportPlainMissing(report) {
    const fidelity = report.fidelity || {};
    const warnings = new Set(report.warnings || []);
    const missing = report.missing || [];
    const rules = passportRuleStats(report);
    const items = [];
    if (detachLayerValue(fidelity, "messages") !== "full") items.push("完整的对话内容");
    if (detachLayerValue(fidelity, "runtime_git") !== "full") items.push("项目代码现场");
    if (detachLayerValue(fidelity, "tool_calls") !== "full") items.push("完整的工具调用结果");
    if (detachLayerValue(fidelity, "system_prompt") !== "full") items.push("完整的系统提示词");
    if (detachLayerValue(fidelity, "runtime_env") !== "full") items.push("环境变量的具体值");
    if (!rules.total) items.push("规则与决策记录");
    if (warnings.has("memory_missing") || missing.some((item) => /^memory\//.test(String(item)))) items.push("任务/决策/证据");
    return Array.from(new Set(items));
  }

  function passportFriendlyWarnings(report, missingItems) {
    const fidelity = report.fidelity || {};
    const warnings = new Set(report.warnings || []);
    const missing = report.missing || [];
    const rules = passportRuleStats(report);
    const items = [];
    if (detachLayerValue(fidelity, "messages") !== "full") items.push("对话记录只带过来一部分，关键结论请对照技术详情。");
    if (detachLayerValue(fidelity, "runtime_git") !== "full") items.push("没有项目代码现场：如果要接上 TRAE / Claude / Codex，仍需另选一个包含源码的真实项目目录。");
    if (detachLayerValue(fidelity, "tool_calls") !== "full") items.push("工具调用只有部分记录，部分调用结果可能看不到。");
    if (detachLayerValue(fidelity, "runtime_env") === "names_only") items.push("环境变量只记录了名字，没有记录具体值。");
    if (detachLayerValue(fidelity, "system_prompt") !== "full") items.push("系统提示词只带过来一部分，新对话的行为可能与原来不同。");
    if (warnings.has("memory_missing") || missing.some((item) => /^memory\//.test(String(item)))) {
      items.push(rules.source === "derived"
        ? `来源没有正式任务/决策记录；已从对话与项目说明中提取 ${rules.total} 条规则/决策供接手参考。`
        : "没有任务、决策和证据记录。");
    }
    if (warnings.has("policy_missing") || missing.some((item) => /^policy\//.test(String(item)))) {
      if (!(rules.source === "derived" && rules.total > 0)) items.push("没有规则和守卫记录。");
    }
    if (missing.some((item) => /^(role|goals|capabilities):/.test(String(item)))) items.push("原会话没有记录 agent 的角色、目标或能力清单，只能作为来源参考。");
    if (warnings.has("runtime_dependencies_unavailable")) items.push("没有扫描项目依赖清单。");
    if (warnings.has("runtime_processes_unavailable") || warnings.has("runtime_open_files_unavailable") || warnings.has("runtime_terminal_unavailable")) {
      items.push("没有运行中的进程、打开文件或终端会话信息。");
    }
    if (warnings.has("not_full_agent_transfer") && !missingItems.includes("项目代码现场")) items.push("这不是一次全量转移，请按下面的接手说明继续。");
    if (!items.length) items.push("没有发现影响接手的缺失项。");
    return Array.from(new Set(items));
  }

  function renderPassport() {
    const report = S.passportInspect || {};
    const missing = report.missing || [];
    const warnings = report.warnings || [];
    const host = report.source_host || {};
    const counts = report.rule_counts || {};
    const fidelity = report.fidelity || {};
    const sourceLabel = passportSourceLabel(report);
    const title = report.display_name || report.agent_id || "未命名会话";
    const messageFull = detachLayerValue(fidelity, "messages") === "full";
    const gitState = detachLayerValue(fidelity, "runtime_git");
    const gitPlain = gitState === "full" ? "已带入" : gitState === "partial" ? "只带入一部分" : "没有带入（剥离时未采集项目仓库）";
    const ruleStats = passportRuleStats(report);
    const ruleTotal = ruleStats.total;
    const missingPlain = passportPlainMissing(report);
    const friendlyWarnings = passportFriendlyWarnings(report, missingPlain);

    $("passport-path-line").hidden = false;
    $("passport-path").textContent = S.passport;
    setPill($("passport-pill"), "ok", "只读检查通过");
    const sourceShort = { codex: "Codex", claude: "Claude Code", cursor: "Cursor", antigravity: "Antigravity", trae: "TRAE", legacy: "legacy 项目包", paste: "粘贴文本" }[report.source_kind]
      || sourceLabel.split(" ")[0] || "agent";
    setPill($("passport-pill-state"), "info", sourceShort);
    $("passport-plain-summary").textContent =
      `这个交接包来自 ${sourceLabel} 会话《${title}》。` +
      (messageFull ? "对话记录已完整带入。" : "对话记录只带入了一部分。") +
      (missingPlain.length ? `没有完整带入：${missingPlain.join("、")}。` : "关键内容已完整带入，可以继续接手。") +
      (gitState !== "full" ? " 因为缺少项目代码现场，接上目标工具时必须另选一个包含源码的真实项目目录；本包不会恢复原项目代码快照。" : "");
    keysGrid($("passport-facts"), [
      ["会话标题", title],
      ["来源", sourceLabel],
      ["对话内容", messageFull ? "已完整带入" : detachFidelityText("messages", detachLayerValue(fidelity, "messages"))],
      ["代码现场", gitPlain],
      ["规则/决策", ruleTotal ? `已提取 ${ruleTotal} 条` : "没有提取到"],
      ["完整性校验", report.checksums_verified ? `通过（${report.checksums_verified} 项）` : "已通过"],
    ]);
    renderPassportMetrics(report);
    renderDerivedRules(report);
    renderFidelity(fidelity);
    $("passport-missing").hidden = false;
    $("passport-missing").innerHTML = "<b>接手前需要知道：</b>" +
      "<ul class=\"tight\">" + friendlyWarnings.map((item) => `<li>${esc(item)}</li>`).join("") + "</ul>";

    keysGrid($("passport-technical-facts"), [
      ["agent_id", report.agent_id || "—"],
      ["display_name", report.display_name || "—"],
      ["identity_source", report.identity_source || "—"],
      ["source_kind", report.source_kind || "—"],
      ["来源宿主", [host.tool, host.product, host.version].filter(Boolean).join(" · ") || "unknown"],
      ["turn / 消息 / 工具调用", `${report.turn_count || 0} / ${report.message_count || 0} / ${report.tool_call_count || 0}`],
      ["运行时 Git", (report.runtime && report.runtime.git && report.runtime.git.status) || "unavailable"],
      ["规则", ["active", "superseded", "abandoned", "unresolved"].map((key) => `${key} ${counts[key] || 0}`).join(" / ")],
      ["校验 checksum", report.checksums_verified || 0],
    ]);
    const rawItems = missing.map((item) => `<li>${esc(item)}</li>`)
      .concat(warnings.map((item) => `<li><code>${esc(item)}</code></li>`));
    $("passport-technical-missing").innerHTML = "<b>缺失项与警告（不隐藏）· 技术详情：</b>" +
      (rawItems.length ? `<ul class="tight">${rawItems.join("")}</ul>` : '<div class="hint">无缺失项。</div>');
    $("passport-inspect-card").hidden = false;
    $("passport-attach-card").hidden = false;
    $("passport-attach-error").hidden = true;
    S.passportFlowStep = "config";
    updatePassportFlowView();
    const sourceTitle = $("passport-source-title");
    if (sourceTitle) {
      const shortTitle = shortPassportTitle(title, 24);
      sourceTitle.textContent = shortTitle;
      sourceTitle.title = title;
      sourceTitle.dataset.fullTitle = title;
    }
    const fullTitleButton = $("btn-passport-full-title");
    if (fullTitleButton) fullTitleButton.hidden = String(title).length <= shortPassportTitle(title, 24).length;
    const sourceMeta = $("passport-source-meta");
    if (sourceMeta) {
      sourceMeta.hidden = true;
      sourceMeta.textContent = "";
    }
    if (!$("passport-out").value.trim()) $("passport-out").value = joinPath(dirOf(S.passport), "agent-context");
    if (!$("passport-repo").value.trim() && $("repo-path").value.trim()) $("passport-repo").value = $("repo-path").value.trim();
    if (!$("passport-root").value.trim() && $("root-path").value.trim()) $("passport-root").value = $("root-path").value.trim();
    togglePassportTarget();
    $("project-name").textContent = report.display_name || report.agent_id || "交接包";
    $("project-route").textContent = "来自 " + sourceLabel;
    $("project-baseline").textContent = "只读检查通过";
    $("rail-sha").textContent = "交接包 " + (report.passport_id || "—");
    $("open-sha").textContent = report.passport_id || "—";
    $("open-sub").textContent = `${report.agent_id || "—"} · ${report.turn_count || 0} 轮对话`;
    updateStatus();
  }

  function togglePassportTarget() {
    const target = $("passport-target").value || "trae_workspace";
    const generic = target === "generic";
    const trae = target === "trae_workspace";
    const claude = target === "claude_workspace";
    const codex = target === "codex_thread";
    const cursor = target === "cursor_workspace";
    const antigravity = target === "antigravity_workspace";
    const workspace = trae || claude || cursor || antigravity;
    const nativeOpen = trae || cursor || antigravity;
    const repo = $("passport-repo").value.trim();
    const out = $("passport-out").value.trim();
    const root = $("passport-root").value.trim();
    const hasRepo = !generic && !!repo;
    $("passport-repo-label").hidden = generic;
    $("passport-out-label").hidden = !generic;
    $("passport-root-label").hidden = generic || !hasRepo || codex;
    $("passport-open-line").hidden = !nativeOpen;
    if ($("passport-open-text")) {
      $("passport-open-text").textContent = trae
        ? "恢复后自动用 TRAE 打开工作区"
        : cursor
          ? "恢复后自动用 Cursor 打开工作区"
          : "恢复后自动用 Antigravity 打开工作区";
    }
    if ($("passport-open-tip")) {
      $("passport-open-tip").title = trae
        ? "勾选后会在生成工作区后请求 TRAE 打开该独立工作区文件夹；同一工作区 10 分钟内只触发一次。"
        : "仅打开隔离工作区文件夹，不会恢复或创建原生聊天窗口/会话；同一工作区 10 分钟内只触发一次。";
    }
    const armLine = $("passport-arm-hooks-line");
    if (armLine) armLine.hidden = !trae;
    const repoTitle = $("passport-repo-title");
    if (repoTitle) {
      repoTitle.innerHTML = '目标项目目录（必选） <span class="help-tip" title="接手需要指向包含项目源码的真实项目目录；优先使用 Git 仓库，无 Git 时复制完整源码到独立工作区。">?</span>';
    }
    const outTitle = $("passport-out-title");
    if (outTitle) {
      outTitle.innerHTML = '输出目录（必须为空） <span class="help-tip" title="仅用于写出交接材料和工作区副本，不会修改原项目和原会话。">?</span>';
    }
    $("passport-repo").placeholder = "选择真实项目目录（优先 Git 仓库）";
    if (S.enhanceHelpTips) S.enhanceHelpTips($("passport-tool-card") || document);
    const targetLabel = trae
      ? "TRAE"
      : claude
        ? "Claude Code"
        : cursor
          ? "Cursor"
          : antigravity
            ? "Antigravity"
            : codex
              ? "Codex"
              : "仅导出交接材料";
    const actionLabel = generic
      ? "仅导出交接材料"
      : trae
        ? "生成 TRAE 工作区"
        : claude
          ? "生成 Claude 工作区"
          : cursor
            ? "生成 Cursor 工作区"
            : antigravity
              ? "生成 Antigravity 工作区"
              : "新建 Codex 线程";
    $("btn-passport-attach").textContent = actionLabel;
    const hints = {
      generic: "仅导出交接材料：不打开任何 Agent，只把接手上下文写成文件。需要继续开发请选择目标工具并指定真实项目目录。",
      trae_repo: "TRAE 项目工作区：代码项目优先恢复独立工作区；无 Git 但含完整源码的项目使用完整项目快照复制到独立工作区；写入接手规则、历史检索连接与入口文件，可选一次性接手提示。不会自动创建聊天会话。",
      claude_repo: "Claude Code 项目工作区：代码项目优先恢复独立工作区；无 Git 但含完整源码的项目使用完整项目快照复制到独立工作区；写入 CLAUDE.md 入口与历史检索连接。不会自动创建原生会话。",
      cursor_repo: "Cursor 项目工作区：代码项目优先恢复独立工作区；无 Git 但含完整源码的项目使用完整项目快照复制到独立工作区；写入 .cursor/rules/agenttransfer-handoff.mdc 与 .cursor/mcp.json。不会恢复或创建原生聊天会话。",
      antigravity_repo: "Antigravity 项目工作区：代码项目优先恢复独立工作区；无 Git 但含完整源码的项目使用完整项目快照复制到独立工作区；写入 .agents/rules/agenttransfer_handoff.md、GEMINI.md 受管块与 .agents/agenttransfer-mcp.json。不会恢复或创建原生聊天窗口。",
      codex_repo: "Codex 项目线程（实验性）：以所选真实项目目录为项目所在目录新建线程并注入历史；目录必须包含项目源码；不会自动打开 Codex 窗口。",
      missing_repo: "接手必须选择包含项目源码的真实项目目录；纯对话请在“会话中心”查看、搜索或归档，不再生成仅含交接材料的普通工作区。",
    };
    const hintKey = generic
      ? "generic"
      : workspace
        ? (hasRepo
          ? (trae ? "trae_repo" : claude ? "claude_repo" : cursor ? "cursor_repo" : "antigravity_repo")
          : "missing_repo")
        : (hasRepo ? "codex_repo" : "missing_repo");
    $("passport-attach-hint").textContent = hints[hintKey];
    let previewText = "";
    if (generic) {
      previewText = out
        ? `输出目录：${out}\n仅导出交接材料（写文件），不打开任何 Agent。`
        : "请选择空的输出目录：交接材料会直接写到该目录。";
    } else if (workspace) {
      const writes = trae
        ? "规则 / 历史检索连接 / 接手提示入口"
        : claude
          ? "CLAUDE.md / 历史检索连接入口"
          : cursor
            ? ".cursor/rules/agenttransfer-handoff.mdc / .cursor/mcp.json / 材料目录"
            : ".agents/rules/agenttransfer_handoff.md / GEMINI.md 受管块 / .agents/agenttransfer-mcp.json / 材料目录";
      previewText = hasRepo
        ? `目标：${targetLabel} 项目工作区\n代码项目目录：${repo}\n独立工作区根目录：${root || "代码项目旁的 agentpassport-workspaces"}\n代码项目：优先使用独立工作区；无 Git 完整源码项目：使用完整项目快照复制到独立工作区。\n将写入：项目代码副本/独立工作区、交接材料、${writes}与接手报告。`
        : `目标：${targetLabel} 项目工作区\n必须选择包含项目源码的真实项目目录（优先 Git 仓库）；不会生成仅包含交接材料的普通工作区。`;
    } else if (codex) {
      previewText = hasRepo
        ? `目标：Codex 项目线程（实验性）\n工作目录：${repo}\n将新建 Codex 线程并注入历史；不会自动打开 Codex 窗口，报告默认保存到运行目录。`
        : "目标：Codex 项目线程（实验性）\n必须选择包含项目源码的真实项目目录；不保留无项目独立线程路径。";
    }
    const preview = $("passport-destination-preview");
    if (preview) preview.hidden = false;
    const previewNode = $("passport-destination-preview-text");
    if (previewNode) previewNode.textContent = previewText;
    const note = $("passport-target-note");
    if (note) {
      let noteText = "";
      if (trae) {
        const hookNote = armLine && !armLine.hidden && $("passport-arm-hooks") && $("passport-arm-hooks").checked
          ? "已勾选一次性接手提示：工作区生成后需在 TRAE 信任并启用项目自动采集，新建会话首次触发会自动带入接手内容。"
          : "";
        noteText = [hookNote].filter(Boolean).join(" ");
      } else if (claude) {
        noteText = "工作区会用 CLAUDE.md 指引新会话先阅读 @AGENTTRANSFER_HANDOFF.md；Claude 内仍需你新建会话。";
      } else if (cursor) {
        noteText = "工作区会写入 .cursor/rules/agenttransfer-handoff.mdc 与 .cursor/mcp.json；在 Cursor 中新建对话即可继续。不会恢复或创建原生聊天会话。";
      } else if (antigravity) {
        noteText = "工作区会写入 .agents/rules/agenttransfer_handoff.md、GEMINI.md 受管块与 .agents/agenttransfer-mcp.json；在 Antigravity 中新建对话即可继续。不会恢复或创建原生聊天窗口。";
      } else if (codex) {
        noteText = "实验性限制：新建的线程不是原会话；注入历史项不可回读、不会重放工具调用。";
      }
      note.textContent = noteText.trim();
    }
    syncPassportTargetCards(target);
    renderPassportMetrics(S.passportInspect);
  }

  async function openPassport(path, options) {
    options = options || {};
    if (S.busy) return;
    const my = ++S.epoch;
    const startedMode = S.mode;
    const continueBtn = $("btn-detach-continue");
    if (options.fromGive && continueBtn) {
      continueBtn.disabled = true;
      continueBtn.textContent = "正在检查交接包…";
    }
    clearPassportUI();
    hideError($("passport-error"));
    hideError($("detach-error"));
    try {
      const data = await withBusy("正在检查交接包…", () => api("passport/open", path ? { path } : {}));
      if (my !== S.epoch || S.mode !== startedMode) return;
      clearBundleUI();
      clearReceiveUI();
      S.passport = data.passport;
      S.passportInspect = data.inspect;
      S.passportAttach = null;
      S.currentStep = "open";
      if (S.mode !== "b") setMode("b");
      showStep("open");
      markStep("open");
      renderPassport();
      S.passportFlowStep = "config";
      updatePassportFlowView();
      const main = document.querySelector(".main");
      if (main) main.scrollTop = 0;
      toast("交接包已通过检查，请确认接手配置");
    } catch (error) {
      if (my !== S.epoch || S.mode !== startedMode) return;
      if (error.code === "cancelled") {
        toast("已取消选择");
        return;
      }
      const inGiveResult = S.mode !== "b" && $("detach-result") && !$("detach-result").hidden;
      const errorBox = inGiveResult ? $("detach-error") : $("passport-error");
      showFriendlyError(errorBox, error);
      if (inGiveResult) {
        if (!errorBox.textContent.includes("重新检查")) {
          errorBox.insertAdjacentHTML("beforeend", '<div class="hint" style="margin-top:5px">请确认交接包位置有效，或重新生成后再点击“检查并接手”。</div>');
        }
        setPill($("detach-pill"), "bad", "检查失败");
        toast("交接包检查失败，请查看当前页提示");
      } else {
        setPill($("passport-pill"), "bad", "检查失败");
      }
      setPill($("status-pill"), "bad", "交接包检查失败");
      $("open-sha").textContent = "未通过";
      $("open-sub").textContent = "未通过检查";
    } finally {
      if (continueBtn) {
        continueBtn.disabled = false;
        continueBtn.textContent = "检查并接手";
      }
    }
  }

  async function refreshPassport() {
    if (!S.passport || S.busy) return;
    try {
      const data = await withBusy("正在重新检查交接包…", () => api("passport/inspect", { path: S.passport }));
      S.passport = data.passport;
      S.passportInspect = data.inspect;
      renderPassport();
      toast("保真度已刷新");
    } catch (error) {
      showFriendlyError($("passport-error"), error);
    }
  }

  // ------------------------------------------------------------------
  // detach from a source session (phase 17)
  // ------------------------------------------------------------------
  const DETACH_STAGES = [
    ["probing", "读取来源"],
    ["snapshotting", "记录代码现场"],
    ["parsing", "整理对话"],
    ["verifying", "检查交接包"],
    ["published", "完成"],
  ];
  const DETACH_TERMINAL = ["published", "failed", "interrupted"];

  function detachSource() {
    return S.detach.source;
  }

  const TRAE_UNCOLLECTED_LABELS = {
    tool_calls: "工具调用",
    tool_results: "工具结果",
    approvals: "逐次审批",
    system_prompt: "系统提示词",
    model: "模型信息",
    attachments: "附件 / 图片",
    intermediate_assistant_steps: "助手中间步骤",
  };

  const TRAE_ATTR_META = {
    verified: { label: "已核验", cls: "ok", note: "会话记录的工作目录与所选项目一致" },
    mismatch: { label: "不匹配", cls: "bad", note: "会话记录的项目目录与所选代码项目不一致，不能交出" },
    recorded: { label: "已记录目录", cls: "neutral", note: "会话记录了项目目录；选择代码项目后核验归属" },
    unverified: { label: "未记录目录", cls: "warn", note: "会话没有记录项目目录，无法核验项目归属" },
  };

  function currentTraeMode() {
    return "collected";
  }

  function setTraeMode(mode, options) {
    S.detach.traeMode = "collected";
    document.querySelectorAll("#detach-trae-modes button").forEach((button) => {
      button.classList.toggle("on", button.dataset.traeMode === "collected");
    });
    const collected = true;
    if ($("detach-trae-collected")) $("detach-trae-collected").hidden = false;
    if ($("detach-trae-note")) $("detach-trae-note").hidden = true;
    if ($("detach-hint")) {
      $("detach-hint").textContent = "TRAE 只交出已自动采集的会话；没有采集记录时不会静默降级。";
    }
    if ($("detach-trae-snapshot-hint")) $("detach-trae-snapshot-hint").hidden = false;
    if (!(options && options.keepSelection === true)) {
      S.detach.selected = [];
    }
    if (collected) {
      const env = S.detach.env.trae;
      if (env) renderTraeEnv(env);
      else if ((!options || options.refresh !== false) && S.health) refreshDetachEnv("trae");
    } else {
      updateDetachSelectionUi("trae");
    }
  }

  function setDetachSource(source) {
    S.detach.source = source;
    S.detach.selected = [];
    const selectionLine = $("detach-selection-line");
    if (selectionLine) selectionLine.hidden = true;
    document.querySelectorAll("#detach-sources button").forEach((button) => {
      button.classList.toggle("on", button.dataset.source === source);
    });
    const more = $("detach-other-sources");
    if (more && (source === "paste" || source === "legacy")) more.open = true;
    $("detach-claude").hidden = source !== "claude";
    $("detach-codex").hidden = source !== "codex";
    if ($("detach-cursor")) $("detach-cursor").hidden = source !== "cursor";
    if ($("detach-antigravity")) $("detach-antigravity").hidden = source !== "antigravity";
    if ($("detach-legacy")) $("detach-legacy").hidden = source !== "legacy";
    $("detach-trae").hidden = source !== "trae";
    $("detach-paste").hidden = source !== "paste";
    updateDetachFilterBadge(source);
    const pasteMode = source === "paste";
    const legacyMode = source === "legacy";
    const hideProject = pasteMode || legacyMode;
    const isTrae = source === "trae";
    const repoInput = $("detach-repo");
    if (repoInput && repoInput.dataset.autoFilled === "1" && repoInput.value.trim()) {
      repoInput.value = "";
      delete repoInput.dataset.autoFilled;
    }
    if ($("detach-repo-block")) $("detach-repo-block").hidden = hideProject;
    if ($("detach-capture-git-block")) $("detach-capture-git-block").hidden = hideProject || isTrae;
    if ($("detach-trae-snapshot-hint")) $("detach-trae-snapshot-hint").hidden = !isTrae;
    if ($("detach-handoff-label")) $("detach-handoff-label").hidden = hideProject;
    const repoTitle = $("detach-repo-title");
    if (repoTitle) {
      repoTitle.textContent = isTrae ? "关联代码项目（必需）" : "关联代码项目（可选）";
    } else if ($("detach-repo-label") && $("detach-repo-label").firstChild) {
      $("detach-repo-label").firstChild.textContent = isTrae ? "关联代码项目（必需）" : "关联代码项目（可选）";
    }
    const repoHelpText = isTrae
      ? "TRAE 需要选择包含项目源码的目录，用于核验会话归属并采集代码现场。"
      : "选择这些对话对应的本地 Git 项目。勾选“保存当前代码修改”后，会把已暂存、未暂存及可捕获的新增文件一起带入交接包。";
    if ($("detach-repo-help")) {
      $("detach-repo-help").textContent = repoHelpText;
    }
    const repoTip = $("detach-repo-tip");
    if (repoTip) repoTip.dataset.tip = repoHelpText;
    document.querySelectorAll("#detach-advanced [data-adv-source]").forEach((node) => {
      node.hidden = hideProject || node.dataset.advSource !== source;
    });
    if ($("detach-advanced")) {
      $("detach-advanced").hidden = hideProject;
      if (hideProject) $("detach-advanced").open = false;
    }
    if (source !== "codex" && $("detach-drafts")) $("detach-drafts").hidden = true;
    if ($("detach-hint")) {
      $("detach-hint").textContent = source === "legacy"
        ? "旧格式交接包不列会话；选择文件或目录后可直接转成交接包。"
        : (source === "trae"
          ? "TRAE 只交出已自动采集的会话；没有采集记录时不会静默降级。"
          : (source === "paste"
            ? "读不到本机会话时用粘贴兜底；粘贴内容会标记为未核验。"
            : (source === "cursor"
              ? "只读提取 Cursor 本地会话；可勾选同一项目下多个会话合并生成一个交接包。"
              : (source === "antigravity"
                ? "只读提取 Antigravity 本地会话；已过滤后台子代理与执行记录，可勾选同一项目下多个会话合并生成一个交接包。"
                : "可勾选同一项目下的多个会话（一次一个交接包）、选择保存位置后开始；同一会话不能同时生成两份交接包。"))));
    }
    syncTraeMirror();
    syncCaptureGate();
    if (source === "trae") {
      setTraeMode(currentTraeMode(), { refresh: false });
      const traeEnv = S.detach.env.trae;
      if (traeEnv) renderTraeEnv(traeEnv);
      else if (S.health) refreshDetachEnv("trae");
      return;
    }
    if (source === "paste") {
      updatePasteCount();
      return;
    }
    const env = S.detach.env[source];
    if (env) renderDetachEnv(source, env);
    else if (source !== "legacy" && S.health) refreshDetachEnv(source);
  }

  function updatePasteCount() {
    const box = $("detach-paste-text");
    $("detach-paste-count").textContent = (box.value.length || 0) + " 字符";
  }

  async function readClipboardIntoPaste() {
    try {
      const data = await api("passport/clipboard-read");
      $("detach-paste-text").value = data.text || "";
      updatePasteCount();
      toast("已读取剪贴板 " + (data.char_count || 0) + " 字符");
    } catch (error) {
      toast(error.code + " · " + error.message + (error.detail ? " · " + error.detail : ""));
    }
  }

  function detachSessionTable(source) {
    if (source === "trae") return $("detach-trae-table");
    const id = {
      claude: "detach-claude-table",
      codex: "detach-codex-table",
      cursor: "detach-cursor-table",
      antigravity: "detach-antigravity-table",
    }[source] || "detach-codex-table";
    return $(id);
  }

  const TITLE_SOURCE_LABELS = {
    session_field: "会话记录标题",
    desktop_title: "Claude 桌面会话标题",
    agent_description: "子会话说明",
    name_field: "Codex 会话名称",
    title_field: "Codex 会话标题",
    preview_field: "首条消息回退",
    composer_name: "Cursor 会话名称",
    workspace_title: "Cursor 工作区标题",
    summary_title: "Antigravity 会话标题",
    first_message: "首条用户消息摘要",
  };
  const FALLBACK_TITLE_SOURCES = { first_message: true, preview_field: true, none: true };

  function truncateChars(value, limit) {
    const chars = Array.from(String(value || ""));
    return chars.length > limit ? chars.slice(0, limit).join("") + "…" : chars.join("");
  }

  function claudeHasRealTitle(item) {
    if (!item || !item.title) return false;
    if (item.title_source) return !FALLBACK_TITLE_SOURCES[item.title_source];
    return true;
  }

  function displayTitle(item) {
    if (!item) return "未命名会话";
    if (claudeHasRealTitle(item)) return item.title;
    const preview = item.preview || item.first_user_message || "";
    if (preview) return "首条消息：" + truncateChars(preview, 24);
    return "未命名会话";
  }

  function detachDisplayLabel(source, item) {
    return displayTitle(item);
  }

  function shortWorkspace(cwd) {
    const raw = String(cwd || "").replace(/^\\\\\?\\/, "").replace(/\//g, "\\");
    if (!raw) return "—";
    const parts = raw.split("\\").filter(Boolean);
    if (parts.length <= 2) return raw;
    return parts.slice(-2).join("\\");
  }

  function detachCompatKey(source, item) {
    if (source === "trae") {
      const repoInput = $("detach-trae-repo");
      const repoValue = repoInput ? String(repoInput.value || "").trim() : "";
      if (repoValue) return "trae-repo:" + normalizePath(repoValue);
      const candidates = (item && item.project_candidates) || [];
      const rawCwd = String((item && (item.cwd || candidates[0])) || "")
        .replace(/^\\\\\?\\/, "").replace(/\//g, "\\").replace(/\\+$/, "").toLowerCase();
      return rawCwd ? "trae-cwd:" + rawCwd : "trae-unowned";
    }
    const workspace = item && (item.project_path || item.cwd);
    const raw = String(workspace || "").replace(/^\\\\\?\\/, "").replace(/\//g, "\\").replace(/\\+$/, "").toLowerCase();
    if (raw) return "cwd:" + raw;
    if (source === "codex") return "project:" + ((item && item.project) || "ungrouped");
    return "group:" + String((item && item.group) || "ungrouped").toLowerCase();
  }

  function detachGroupOf(source, item) {
    if (source === "trae") {
      const candidates = (item && item.project_candidates) || [];
      const raw = String((item && (item.cwd || candidates[0])) || "")
        .replace(/^\\\\\?\\/, "").replace(/\//g, "\\").replace(/\\+$/, "");
      if (raw) {
        const parts = raw.split("\\").filter(Boolean);
        return { key: "trae-cwd:" + raw.toLowerCase(), label: parts[parts.length - 1] || raw, order: 0 };
      }
      return { key: "trae-unowned", label: "未记录工作目录", order: 1 };
    }
    if (source === "codex") {
      const name = item.project || "未归组";
      return {
        key: item.project ? "project:" + item.project : "ungrouped",
        label: name,
        order: item.project ? Number(item.project_order == null ? 999998 : item.project_order) : 999999,
      };
    }
    const raw = String(item.project_path || "").replace(/^\\\\\?\\/, "").replace(/\//g, "\\").replace(/\\+$/, "");
    if (raw) {
      const parts = raw.split("\\").filter(Boolean);
      const name = item.project || parts[parts.length - 1] || raw;
      return { key: "cwd:" + raw.toLowerCase(), label: name, order: 0 };
    }
    const group = String(item.group || "未归组");
    return { key: "group:" + group.toLowerCase(), label: "未关联项目", order: 1 };
  }

  function detachSelectedIds() {
    return S.detach.selected.map((entry) => entry.session_id);
  }

  function isDetachSelected(sessionId) {
    return S.detach.selected.some((entry) => entry.session_id === sessionId);
  }

  function findDetachSession(source, sessionId) {
    return (S.detach.sessions[source] || []).find((row) => row.session_id === sessionId) || null;
  }

  function clearDetachSelection(source) {
    S.detach.selected = [];
    updateDetachSelectionUi(source || detachSource());
    if (source !== "trae" && source !== "paste") {
      $("detach-hint").textContent = "已清除选择；重新勾选会话后再生成交接包。";
    } else if (source === "trae") {
      $("detach-hint").textContent = "已清除选择；重新勾选已采集会话后再生成交接包。";
    }
  }

  function syncGiveSaveSummary() {
    const out = $("detach-out");
    const target = $("give-save-path");
    if (!target) return;
    const value = out && out.value ? out.value.trim() : "";
    target.textContent = value || "尚未设置保存位置";
  }

  function syncTraeMirror() {
    const repo = $("detach-repo");
    const handoff = $("detach-handoff");
    if ($("detach-trae-repo") && repo) $("detach-trae-repo").value = repo.value;
    if ($("detach-trae-handoff") && handoff) $("detach-trae-handoff").value = handoff.value;
  }

  function syncCaptureGate() {
    const repo = $("detach-repo");
    const box = $("detach-capture-git");
    if (!repo || !box) return;
    const hasRepo = Boolean(repo.value.trim());
    if (!hasRepo) {
      box.disabled = true;
      box.checked = false;
    } else {
      box.disabled = false;
      if (!box.dataset.userSet) box.checked = true;
    }
    const lockHint = $("detach-capture-git-lock");
    if (lockHint) lockHint.hidden = hasRepo;
  }

  function autoFillDetachRepo(source) {
    const input = $("detach-repo");
    if (!input || input.dataset.userSet === "1" || input.value.trim()) return;
    const picked = S.detach.selected && S.detach.selected[0];
    const item = picked ? findDetachSession(source, picked.session_id) : null;
    if (!item) return;
    let candidate = "";
    if (source === "claude") {
      candidate = item.project_path || item.cwd || "";
    } else if (source === "codex") {
      candidate = item.cwd || item.project_path || "";
    } else if (source === "trae" && currentTraeMode() === "collected") {
      const candidates = item.project_candidates || [];
      candidate = item.cwd || (candidates.length === 1 ? candidates[0] : "");
    }
    const value = typeof candidate === "string" ? candidate.replace(/^\\\\\?\\/, "").trim() : "";
    if (!value) return;
    input.value = value;
    input.dataset.autoFilled = "1";
    syncTraeMirror();
    syncCaptureGate();
  }

  function updateDetachSelectionUi(source) {
    const selected = S.detach.selected;
    const isTraeDisk = false;
    const sidePill = $("give-selected-pill");
    if (sidePill) {
      if (isTraeDisk) {
        sidePill.textContent = "已采集会话";
        sidePill.className = "pill info";
      } else {
        sidePill.textContent = selected.length ? `已选 ${selected.length} 项` : "已选 0 项";
        sidePill.className = "pill " + (selected.length ? "ok" : "neutral");
      }
    }
    const sideTitle = $("give-project-title");
    const sideStats = $("give-stats");
    if (selected.length) {
      const first = findDetachSession(source, selected[0].session_id);
      const groupLabel = first ? detachGroupOf(source, first).label : "已选会话";
      if (sideTitle) sideTitle.textContent = groupLabel;
      if (sideStats) {
        if (source === "trae") {
          let userMsgs = 0;
          let assistantMsgs = 0;
          let incomplete = 0;
          selected.forEach((entry) => {
            const item = findDetachSession("trae", entry.session_id);
            if (item) {
              userMsgs += Number(item.user_messages || 0);
              assistantMsgs += Number(item.assistant_replies || 0);
              incomplete += Number(item.incomplete_turns || 0);
            }
          });
          sideStats.innerHTML = `<span><b>${selected.length}</b> 条已采集会话</span>` +
            `<span><b>${userMsgs}</b> 条用户消息</span><span><b>${assistantMsgs}</b> 条助手回复</span>` +
            `<span><b>${incomplete}</b> 轮未完成</span>`;
        } else {
          let records = 0;
          let tools = 0;
          selected.forEach((entry) => {
            const item = findDetachSession(source, entry.session_id);
            if (item) {
              records += Number(item.records != null ? item.records : (item.record_count || 0));
              tools += Number(item.tool_calls || 0);
            }
          });
          sideStats.innerHTML = `<span><b>${selected.length}</b> 条会话</span>` +
            `<span><b>${records}</b> 条记录</span><span><b>${tools}</b> 次工具调用</span>`;
        }
      }
    } else if (isTraeDisk) {
      if (sideTitle) sideTitle.textContent = "已采集会话";
      if (sideStats) sideStats.innerHTML = "<span>只记录已采集会话内容</span>";
    } else {
      if (sideTitle) sideTitle.textContent = source === "trae" ? "尚未选择已采集会话" : "尚未选择会话";
      if (sideStats) sideStats.innerHTML = source === "trae"
        ? "<span>在左侧勾选已采集会话；不会静默降级</span>"
        : "<span>在左侧选择要交出的会话</span>";
    }
    autoFillDetachRepo(source);
    syncGiveSaveSummary();
    const line = $("detach-selection-line");
    if (line) {
      if (!selected.length) {
        line.hidden = true;
        line.innerHTML = "";
      } else {
        line.hidden = false;
        const chips = selected.map((entry) =>
          `<span class="pick-chip" title="${esc(entry.session_id)}"><b>${esc(entry.label || entry.session_id)}</b>` +
          `<button class="link-btn detach-unpick" type="button" data-session="${esc(entry.session_id)}" aria-label="移除">×</button></span>`
        ).join("");
        line.innerHTML = `<span class="pill ok">已选 ${selected.length} 条</span> ${chips} ` +
          `<button class="link-btn" id="btn-detach-selection-clear" type="button">清除全部</button>`;
        line.querySelector("#btn-detach-selection-clear").addEventListener("click", () => clearDetachSelection(source));
        line.querySelectorAll(".detach-unpick").forEach((button) => {
          button.addEventListener("click", (event) => {
            event.stopPropagation();
            S.detach.selected = S.detach.selected.filter((entry) => entry.session_id !== button.dataset.session);
            updateDetachSelectionUi(source);
            if (source !== "trae" && source !== "paste") {
              $("detach-hint").textContent = S.detach.selected.length
                ? `已选 ${S.detach.selected.length} 条同一项目会话。点下方“生成交接包”即可。`
                : "已清除选择；重新勾选会话后再生成交接包。";
            } else if (source === "trae") {
              $("detach-hint").textContent = S.detach.selected.length
                ? `已选 ${S.detach.selected.length} 条 TRAE 已采集会话。点下方“生成交接包”即可。`
                : "已清除选择；重新勾选已采集会话后再生成交接包。";
            }
          });
        });
      }
    }
    const table = detachSessionTable(source);
    if (table) {
      table.querySelectorAll("input.detach-check").forEach((box) => {
        const checked = isDetachSelected(box.dataset.session);
        box.checked = checked;
        const row = box.closest("tr[data-session]");
        if (row) row.classList.toggle("session-picked", checked);
      });
    }
    if (selected.length && source !== "trae" && source !== "paste") {
      const titles = selected.slice(0, 4).map((entry) => entry.label || entry.session_id).join("、");
      $("detach-hint").textContent = `已选 ${selected.length} 条同一项目会话：${titles}${selected.length > 4 ? " 等" : ""}。点下方“生成交接包”即可。`;
    }
    if (selected.length && source === "trae") {
      $("detach-hint").textContent = `已选 ${selected.length} 条 TRAE 已采集会话；将保留原始消息与来源记录，并结合代码项目生成交接包。`;
    }
    if (table) {
      table.querySelectorAll("input.group-check").forEach((box) => {
        const items = detachGroupItems(source, box.dataset.group);
        const picked = items.filter((item) => isDetachSelected(item.session_id)).length;
        const allPicked = items.length > 0 && picked === items.length;
        box.checked = allPicked;
        box.indeterminate = picked > 0 && !allPicked;
        const row = box.closest("tr.group-row");
        if (row) {
          row.classList.toggle("has-picked", picked > 0);
          const button = row.querySelector(".group-pick");
          if (button) button.textContent = allPicked ? "取消全选" : "全选本项目";
        }
      });
    }
  }

  function detachGroupItems(source, groupKey) {
    const showHidden = !!S.detach.showHidden[source];
    return (S.detach.sessions[source] || []).filter((item) => {
      if (detachNoisySource(source) && !showHidden && item.visible === false) return false;
      return detachGroupOf(source, item).key === groupKey;
    });
  }

  function detachGroupCanPick(source, groupItems) {
    if (!groupItems.length) return false;
    const keys = new Set(groupItems.map((item) => detachCompatKey(source, item)));
    return keys.size === 1;
  }

  function setDetachChecked(source, item, checked) {
    const sessionId = item.session_id;
    const label = detachDisplayLabel(source, item);
    if (checked && source === "trae") {
      const attr = (item && item.project_attribution) || {};
      if (attr.status === "mismatch") {
        toast("这条会话记录的项目目录与所选代码项目不一致，不能交出；请更换项目或取消勾选。");
        updateDetachSelectionUi(source);
        return;
      }
    }
    const compatKey = detachCompatKey(source, item);
    if (checked) {
      const existing = S.detach.selected.find((entry) => entry.session_id === sessionId);
      if (!existing) {
        if (S.detach.selected.length && S.detach.selected[0].compatKey !== compatKey) {
          toast("一次只能选择同一个项目 / 目录下的会话；请先清除已选会话。");
          updateDetachSelectionUi(source);
          return;
        }
        S.detach.selected.push({ session_id: sessionId, label, compatKey });
      }
    } else {
      S.detach.selected = S.detach.selected.filter((entry) => entry.session_id !== sessionId);
    }
    updateDetachSelectionUi(source);
    if (!S.detach.selected.length) {
      $("detach-hint").textContent = source === "trae"
        ? "勾选已采集会话后再生成交接包；不会自动降级。"
        : "勾选同一项目下的一条或多条会话，再点“生成交接包”。";
    }
  }

  function selectDetachGroup(source, groupKey, selectAll) {
    const groupItems = detachGroupItems(source, groupKey);
    if (!groupItems.length) return;
    const compatKeys = new Set(groupItems.map((item) => detachCompatKey(source, item)));
    if (compatKeys.size > 1) {
      toast("这个项目下有多个不同的工作目录，不能合并到一次交接；请只勾选同一个目录的会话。");
      updateDetachSelectionUi(source);
      return;
    }
    const allSelected = groupItems.every((item) => isDetachSelected(item.session_id));
    const shouldSelect = typeof selectAll === "boolean" ? selectAll : !allSelected;
    if (!shouldSelect) {
      const ids = new Set(groupItems.map((item) => item.session_id));
      S.detach.selected = S.detach.selected.filter((entry) => !ids.has(entry.session_id));
    } else {
      if (S.detach.selected.length && S.detach.selected[0].compatKey !== detachCompatKey(source, groupItems[0])) {
        toast("一次只能选择同一个项目 / 目录下的会话；请先清除已选会话。");
        updateDetachSelectionUi(source);
        return;
      }
      groupItems.forEach((item) => {
        if (!isDetachSelected(item.session_id)) {
          S.detach.selected.push({
            session_id: item.session_id,
            label: detachDisplayLabel(source, item),
            compatKey: detachCompatKey(source, item),
          });
        }
      });
    }
    updateDetachSelectionUi(source);
    if (!S.detach.selected.length) {
      $("detach-hint").textContent = "勾选同一项目下的一条或多条会话，再点“生成交接包”。";
    }
  }

  const HIDDEN_REASON_LABELS = {
    background: "后台执行 / 实验线程",
    subagent: "子代理线程",
    archived: "已归档会话",
  };

  function renderDetachSessions(source, data) {
    const table = detachSessionTable(source);
    if (!table) return;
    const allSessions = (data && data.sessions) || [];
    S.detach.sessions[source] = allSessions;
    const isCodex = source === "codex";
    const noisy = detachNoisySource(source);
    const hiddenRows = noisy ? allSessions.filter((item) => item.visible === false) : [];
    const showHidden = !!S.detach.showHidden[source];
    const sessions = noisy && !showHidden ? allSessions.filter((item) => item.visible !== false) : allSessions;
    const validIds = new Set(allSessions.map((item) => item.session_id));
    S.detach.selected = S.detach.selected.filter((entry) => validIds.has(entry.session_id));
    if (source === S.detach.source) updateDetachFilterBadge(source);
    const filterBox = $(source + "-session-filter");
    if (filterBox) {
      filterBox.hidden = !noisy || (!hiddenRows.length && !allSessions.length);
      const summary = $(source + "-session-summary");
      if (summary) {
        if (hiddenRows.length) {
          const visibleCount = allSessions.length - hiddenRows.length;
          summary.textContent = showHidden
            ? `找到 ${allSessions.length} 条记录（可见 ${visibleCount} 条，隐藏 ${hiddenRows.length} 条，当前显示全部）`
            : `找到 ${allSessions.length} 条记录，已按当前设置隐藏 ${hiddenRows.length} 条（可见 ${visibleCount} 条）`;
        } else {
          summary.textContent = `找到 ${allSessions.length} 条记录（可见 ${allSessions.length} 条）`;
        }
      }
      const toggle = $(source + "-show-hidden");
      if (toggle) toggle.checked = showHidden;
    }
    const groupMap = new Map();
    sessions.forEach((item) => {
      const group = detachGroupOf(source, item);
      if (!groupMap.has(group.key)) {
        groupMap.set(group.key, { key: group.key, label: group.label, order: group.order, sessions: [] });
      }
      groupMap.get(group.key).sessions.push(item);
    });
    let groups = Array.from(groupMap.values());
    if (isCodex || source === "cursor" || source === "antigravity") {
      groups.sort((a, b) => {
        if ((a.label === "未归组" || a.label === "未关联项目") && b.label !== a.label) return 1;
        if ((b.label === "未归组" || b.label === "未关联项目") && a.label !== b.label) return -1;
        if (a.order !== b.order) return a.order - b.order;
        return a.label.localeCompare(b.label, "zh-CN");
      });
    } else {
      groups.sort((a, b) => a.order - b.order);
    }
    const colCount = isCodex ? 8 : 7;
    const rowsHtml = [];
    if (!sessions.length) {
      let emptyText = "没有找到会话。点击“刷新”重新读取来源。";
      let emptyAction = "";
      if (data && data.available === false) {
        emptyText = "读取失败：当前来源不可用。请检查来源路径或权限后重新刷新。";
      } else if (allSessions.length > 0 && hiddenRows.length > 0 && !showHidden) {
        emptyText = `找到 ${allSessions.length} 条记录，已按当前设置隐藏`;
        emptyAction = ' <button class="btn ghost small" type="button" data-show-hidden-inline>查看隐藏记录</button>';
      }
      rowsHtml.push(`<tr><td colspan="${colCount}" class="hint">${esc(emptyText)}${emptyAction}</td></tr>`);
    }
    groups.forEach((group) => {
      const canPick = detachGroupCanPick(source, group.sessions);
      const picked = group.sessions.filter((item) => isDetachSelected(item.session_id)).length;
      const allPicked = canPick && picked === group.sessions.length;
      const pickControl = canPick
        ? `<input class="group-check" type="checkbox" data-group="${esc(group.key)}"${allPicked ? " checked" : ""} aria-label="全选本项目：${esc(group.label)}">`
        : "";
      const pickAction = canPick
        ? `<button class="btn ghost group-pick" type="button" data-group="${esc(group.key)}">${allPicked ? "取消全选" : "全选本项目"}</button>`
        : `<span class="hint group-note">独立会话，不能合并</span>`;
      rowsHtml.push(
        `<tr class="group-row${picked ? " has-picked" : ""}" data-group="${esc(group.key)}"><td colspan="${colCount}">` +
        `<div class="group-head">${pickControl}` +
        `<span class="group-title">${esc(group.label)}</span>` +
        `<span class="hint">${group.sessions.length} 条对话</span>` +
        pickAction +
        `</div></td></tr>`
      );
      group.sessions.forEach((item) => {
        const label = detachDisplayLabel(source, item);
        let rollout = "—";
        if (isCodex) {
          if (item.rollout_available) rollout = item.rollout_compressed ? "可读取（压缩）" : "可读取";
          else rollout = "不可用";
        }
        const hiddenNote = item.visible === false
          ? `<span class="pill neutral" title="${esc(HIDDEN_REASON_LABELS[item.hidden_reason] || "非用户对话")}">隐藏</span> `
          : "";
        let titleCell;
        if (claudeHasRealTitle(item)) {
          const sourceName = TITLE_SOURCE_LABELS[item.title_source] || "会话标题";
          titleCell = `<td title="${esc(item.title + " · " + sourceName)}">${hiddenNote}${esc(label)}</td>`;
        } else {
          titleCell = `<td class="title-fallback" title="没有真实标题，显示首条用户消息摘要">${hiddenNote}${esc(label)}</td>`;
        }
        const projectCell = isCodex
          ? `<td title="${esc(String(item.cwd || "").replace(/^\\\\\?\\/, ""))}">${esc(shortWorkspace(item.cwd))}</td>`
          : `<td title="${esc(item.project_path ? String(item.project_path).replace(/^\\\\\?\\/, "") : "Claude 桌面端未关联文件夹")}">${esc(item.project_path ? (item.project || shortWorkspace(item.project_path)) : "—")}</td>`;
        const checked = isDetachSelected(item.session_id) ? " checked" : "";
        rowsHtml.push(
          `<tr data-session="${esc(item.session_id)}" data-label="${esc(label)}" class="${item.visible === false ? "session-hidden" : ""}${isDetachSelected(item.session_id) ? " session-picked" : ""}">` +
          `<td><input class="detach-check" type="checkbox" data-session="${esc(item.session_id)}"${checked} aria-label="选择会话"></td>` +
          `${titleCell}${projectCell}` +
          `<td class="mono">${esc(item.session_id)}</td>` +
          `<td>${esc(fmtTime(item.updated_at))}</td>` +
          `<td>${esc(String((item.records != null ? item.records : item.record_count) == null ? "—" : (item.records != null ? item.records : item.record_count)))}</td>` +
          `<td>${esc(String(item.tool_calls == null ? "—" : item.tool_calls))}</td>` +
          (isCodex ? `<td><span class="pill ${item.rollout_available ? "neutral" : "bad"}">${esc(rollout)}</span></td>` : "") +
          `</tr>`
        );
      });
    });
    table.innerHTML = "<thead><tr><th>选</th><th>标题</th><th>项目 / 目录</th>" +
      "<th>会话编号</th><th>更新时间</th><th>记录数</th><th>工具调用</th>" +
      (isCodex ? "<th>原始记录</th>" : "") + "</tr></thead><tbody>" +
      rowsHtml.join("") + "</tbody>";
    table.querySelectorAll("[data-show-hidden-inline]").forEach((button) => {
      button.addEventListener("click", () => {
        S.detach.showHidden[source] = true;
        renderDetachSessions(source, data);
      });
    });
    table.querySelectorAll("input.detach-check").forEach((box) => {
      box.addEventListener("click", (event) => event.stopPropagation());
      box.addEventListener("change", () => {
        const item = findDetachSession(source, box.dataset.session);
        if (item) setDetachChecked(source, item, box.checked);
      });
    });
    table.querySelectorAll("tbody tr[data-session]").forEach((row) => {
      row.addEventListener("click", (event) => {
        if (event.target && (event.target.closest("input, button, a, label"))) return;
        const item = findDetachSession(source, row.dataset.session);
        if (!item) return;
        setDetachChecked(source, item, !isDetachSelected(item.session_id));
      });
    });
    table.querySelectorAll("input.group-check").forEach((box) => {
      box.addEventListener("click", (event) => event.stopPropagation());
      box.addEventListener("change", () => {
        selectDetachGroup(source, box.dataset.group, box.checked);
      });
    });
    table.querySelectorAll(".group-pick").forEach((button) => {
      button.addEventListener("click", (event) => {
        event.stopPropagation();
        selectDetachGroup(source, button.dataset.group);
      });
    });
    updateDetachSelectionUi(source);
  }

  function traeAttrMeta(status) {
    return TRAE_ATTR_META[status] || { label: status || "未核验", cls: "neutral", note: "" };
  }

  function renderTraeSessions(data) {
    const table = $("detach-trae-table");
    if (!table) return;
    const allSessions = (data && data.sessions) || [];
    const usable = allSessions.filter((item) => Number(item.message_count || 0) > 0);
    S.detach.sessions.trae = usable;
    const validIds = new Set(usable.map((item) => item.session_id));
    S.detach.selected = S.detach.selected.filter((entry) => validIds.has(entry.session_id));
    const colCount = 8;
    const rowsHtml = [];
    if (!usable.length) {
      rowsHtml.push(`<tr><td colspan="${colCount}" class="hint">没有带有效消息的 TRAE 已采集会话。</td></tr>`);
    }
    usable.forEach((item) => {
      const label = detachDisplayLabel("trae", item);
      const attr = (item && item.project_attribution) || {};
      const meta = traeAttrMeta(attr.status);
      const mismatch = attr.status === "mismatch";
      const checked = isDetachSelected(item.session_id) ? " checked" : "";
      const disabled = mismatch ? " disabled" : "";
      const partialPill = item.capture_status === "partial"
        ? `<span class="pill warn trae-partial-pill" title="存在未完成轮次、孤立 Stop 或完整性提示">部分采集</span>`
        : "";
      const incomplete = Number(item.incomplete_turns || 0);
      const incompleteCell = incomplete > 0
        ? `<span class="pill warn">${incomplete}</span>`
        : `<span class="hint">0</span>`;
      const cwdText = item.cwd || ((item.project_candidates || [])[0]) || "";
      rowsHtml.push(
        `<tr data-session="${esc(item.session_id)}" data-label="${esc(label)}" class="${isDetachSelected(item.session_id) ? "session-picked " : ""}${mismatch ? "session-mismatch" : ""}">` +
        `<td><input class="detach-check" type="checkbox" data-session="${esc(item.session_id)}"${checked}${disabled} aria-label="选择已采集会话"></td>` +
        `<td class="trae-title" title="${esc(label + (item.preview ? " · " + item.preview : ""))}">${esc(label)}${partialPill}</td>` +
        `<td class="trae-project" title="${esc(cwdText ? cwdText.replace(/^\\\\\?\\/, "") : "会话未记录工作目录")}">${esc(cwdText ? shortWorkspace(cwdText) : "—")}</td>` +
        `<td class="trae-id" title="${esc(item.session_id)}">${esc(item.session_id)}</td>` +
        `<td class="trae-nowrap">${esc(fmtTime(item.updated_at))}</td>` +
        `<td class="trae-nowrap">${esc(String(item.user_messages || 0))} / ${esc(String(item.assistant_replies || 0))}</td>` +
        `<td class="trae-nowrap">${incompleteCell}</td>` +
        `<td class="trae-attr"><span class="pill ${meta.cls}" title="${esc(meta.note + (attr.reason ? " · " + attr.reason : ""))}">${esc(meta.label)}</span></td>` +
        `</tr>`
      );
    });
    table.innerHTML = "<thead><tr><th>选</th><th>会话标题</th><th>项目 / 目录</th><th>会话编号</th><th>最后事件</th><th>用户 / 助手</th><th>未完成</th><th>项目归属</th></tr></thead><tbody>" +
      rowsHtml.join("") + "</tbody>";
    table.querySelectorAll("input.detach-check").forEach((box) => {
      box.addEventListener("click", (event) => event.stopPropagation());
      box.addEventListener("change", () => {
        const item = findDetachSession("trae", box.dataset.session);
        if (item) setDetachChecked("trae", item, box.checked);
      });
    });
    table.querySelectorAll("tbody tr[data-session]").forEach((row) => {
      row.addEventListener("click", (event) => {
        if (event.target && (event.target.closest("input, button, a, label"))) return;
        const item = findDetachSession("trae", row.dataset.session);
        if (!item) return;
        setDetachChecked("trae", item, !isDetachSelected(item.session_id));
      });
    });
    updateDetachSelectionUi("trae");
  }

  function renderTraeEnv(data) {
    const info = data || {};
    const stats = info.stats || {};
    const sessions = info.sessions || [];
    const usable = sessions.filter((item) => Number(item.message_count || 0) > 0);
    const status = info.hooks_status || (info.hooks_connected ? "available" : "not_found");
    const hooksPill = $("trae-hooks-pill");
    if (hooksPill) {
      if (info.hooks_connected) {
        hooksPill.textContent = "已连接自动采集";
        hooksPill.className = "pill ok";
      } else if (status === "empty") {
        hooksPill.textContent = "已连接 · 尚无记录";
        hooksPill.className = "pill warn";
      } else if (status === "error") {
        hooksPill.textContent = "采集记录不可读";
        hooksPill.className = "pill bad";
      } else {
        hooksPill.textContent = "未连接 / 尚无记录";
        hooksPill.className = "pill neutral";
      }
      hooksPill.title = "采集记录位置等原始信息见下方“技术详情”";
    }
    if ($("trae-stat-sessions")) {
      const total = Number(stats.sessions_total || sessions.length || 0);
      const listed = Number(stats.sessions || sessions.length || 0);
      $("trae-stat-sessions").textContent = total > listed
        ? `${listed}（共 ${total}，仅统计前 ${listed} 条）`
        : String(listed);
    }
    if ($("trae-stat-messages")) {
      $("trae-stat-messages").textContent = `${Number(stats.user_messages || 0)} 条用户消息 / ${Number(stats.assistant_replies || 0)} 条助手回复`;
    }
    if ($("trae-stat-incomplete")) {
      $("trae-stat-incomplete").textContent = `${Number(stats.incomplete_turns || 0)} 轮`;
    }
    if ($("trae-stat-db")) {
      $("trae-stat-db").textContent = info.hooks_db || "—";
      $("trae-stat-db").title = info.hooks_db || "";
    }
    const attrPill = $("trae-attr-pill");
    const attrSummary = info.project_attribution || {};
    const counts = attrSummary.counts || {};
    if (attrPill) {
      if (!info.repo) {
        attrPill.textContent = "未选择项目（选择代码项目后核验）";
        attrPill.className = "pill neutral";
      } else if (Number(counts.mismatch || 0) > 0) {
        attrPill.textContent = `${counts.mismatch} 个会话与所选项目不匹配`;
        attrPill.className = "pill bad";
      } else if (usable.length && Number(counts.verified || 0) >= usable.length) {
        attrPill.textContent = `已核验 ${counts.verified} / ${usable.length}`;
        attrPill.className = "pill ok";
      } else if (Number(counts.verified || 0) > 0) {
        attrPill.textContent = `已核验 ${counts.verified} / ${usable.length}，其余无法核验`;
        attrPill.className = "pill warn";
      } else {
        attrPill.textContent = "会话未记录工作目录，无法核验";
        attrPill.className = "pill warn";
      }
      attrPill.title = "会话记录的项目目录与所选代码项目的核验结果";
    }
    const limitsBox = $("trae-limits-list");
    if (limitsBox) {
      const uncollected = (info.uncollected || []).map((key) => TRAE_UNCOLLECTED_LABELS[key] || key);
      const limits = (info.limitations || []).filter((item) => typeof item === "string");
      const parts = [];
      parts.push(`<div><b>未采集：</b>${esc(uncollected.join("、") || "—")}（不编造缺失回复、工具调用或历史决策）</div>`);
      if (limits.length) {
        parts.push(`<div><b>能力限制：</b>${limits.slice(0, 4).map((item) => esc(item)).join("；")}${limits.length > 4 ? " …（详见下方技术详情）" : ""}</div>`);
      }
      const policy = info.collector_policy || {};
      if (policy.exists) {
        const flags = [];
        if (policy.paused) flags.push("采集已暂停");
        if (policy.save_user_prompt === false) flags.push("不保存用户输入");
        if (policy.save_assistant_reply === false) flags.push("不保存助手回复");
        parts.push(`<div><b>采集授权 / 隐私：</b>${flags.length ? esc(flags.join("、")) : "采集设置生效中（当前未限制）"}；生成交接包时遵守既有设置。</div>`);
      }
      limitsBox.innerHTML = parts.join("");
    }
    if ($("trae-last-event")) {
      const last = info.last_event_at ? fmtTime(info.last_event_at) : "—";
      $("trae-last-event").textContent = `事件 ${Number(info.event_count || 0)} 条 · 最近事件 ${last}`;
    }
    if ($("detach-trae-collected-limitations")) {
      const policy = info.collector_policy || {};
      const lines = [
        `采集库：${info.hooks_db || "—"}（exists=${!!info.hooks_db_exists}，status=${status}）`,
        `Hooks 连接：${info.hooks_connected ? "已连接（采集库有事件）" : "未连接 / 尚无事件"}；全局 hooks 配置存在=${!!info.global_hooks_config_exists}`,
        `采集授权 / 隐私策略：${policy.exists ? `已启用（paused=${!!policy.paused}，save_user_prompt=${policy.save_user_prompt !== false}，save_assistant_reply=${policy.save_assistant_reply !== false}）` : "未找到 policy sidecar（沿用默认采集授权）"}`,
        `项目仓库 Hooks 配置：${info.repo_hooks_config ? `${info.repo_hooks_config.path}（exists=${!!info.repo_hooks_config.exists}，managed=${!!info.repo_hooks_config.managed}）` : "尚未选择代码项目"}`,
        "交接包会保留：原始消息、事件时间戳 received_at、来源标识 source_id=trae、capture_method=trae_hook、hook_event 事件引用与 content_sha256。",
        "交接包不会编造：缺失回复、工具调用 / 结果、逐次审批、系统提示词、模型信息、附件；不复制完整原始 Hook 载荷。",
        "项目现场：Git 三层是剥离时的当前仓库快照（current_repo_snapshot），不代表历史对话发生时的项目状态。",
        ...(info.limitations || []).map((item) => String(item)),
      ];
      $("detach-trae-collected-limitations").innerHTML = lines.map((line) => `<div>${esc(line)}</div>`).join("");
    }
    const emptyBox = $("trae-empty-guide");
    const tableWrap = $("detach-trae-table-wrap");
    const empty = usable.length === 0;
    if (emptyBox) {
      emptyBox.hidden = !empty;
      if (empty && $("trae-empty-reason")) {
        let reason = "先打开首次连接引导完成 TRAE 会话自动采集，在 TRAE 中完成一次对话后再回来刷新。没有采集记录时不会静默降级。";
        if (status === "not_found") {
          reason = "还没有检测到 TRAE 自动采集记录。请打开首次连接引导完成接入，并在 TRAE 中完成一次对话。";
        } else if (status === "empty") {
          reason = "自动采集已连接但还没有记录。请在 TRAE 中完成一次对话后再刷新。";
        } else if (status === "error") {
          reason = "TRAE 的采集记录暂时不可读，请检查采集记录位置与权限后刷新。";
        } else if (sessions.length) {
          reason = "已连接自动采集，但当前会话都没有带时间戳的有效消息；请先在 TRAE 中完成对话后再刷新。";
        }
        $("trae-empty-reason").textContent = reason;
      }
    }
    if (tableWrap) tableWrap.hidden = empty;
    renderTraeSessions(info);
  }

  const CODEX_BOUNDARY_MARKERS = [
    "存储文件名按当前探测固定为",
    "使用 SQLite 文件副本读取",
    "仅解压",
    "item_json",
    "压缩 rollout",
  ];

  function isCodexBoundaryLimitation(text) {
    const value = String(text || "");
    return CODEX_BOUNDARY_MARKERS.some((marker) => value.includes(marker));
  }

  function renderDetachEnv(source, data) {
    if (source === "trae") {
      renderTraeEnv(data);
      updateDetachSelectionUi("trae");
      return;
    }
    if (source === "claude") {
      if (!$("detach-claude-home").value.trim() && data.home) $("detach-claude-home").value = data.home;
      const cli = data.cli || {};
      $("detach-claude-cli").value = cli.found
        ? (cli.version || "已找到（版本未读取）")
        : "未找到 CLI（不影响读取会话文件）";
      const techLimits = $("detach-claude-limitations");
      if (techLimits) {
        techLimits.innerHTML = (data.limitations || []).length
          ? "<b>来源限制：</b>" + data.limitations.slice(0, 6).map((item) => `<div>${esc(item)}</div>`).join("")
          : "没有来源限制。";
      }
      const note = $("detach-claude-note");
      if (data.available === false) {
        note.hidden = false;
        note.innerHTML = "<b>来源不可用：</b>" + ((data.limitations || ["没有找到 Claude 会话目录。"]).slice(0, 6).map((item) => `<div>${esc(item)}</div>`).join(""));
      } else {
        note.hidden = true;
      }
      renderDetachSessions("claude", data);
    } else if (source === "codex") {
      if (!$("detach-codex-home").value.trim() && data.home) $("detach-codex-home").value = data.home;
      $("detach-codex-status").value = data.available ? "可用（只读）" : "不可用";
      const zstd = data.zstd || {};
      if (zstd.available) {
        $("detach-zstd-status").value = "v" + (zstd.version || "?") + " · " + (zstd.kind || "external");
        if (zstd.kind === "external" && zstd.path && !$("detach-zstd").value.trim()) $("detach-zstd").value = zstd.path;
      } else {
        $("detach-zstd-status").value = "不可用 · " + (zstd.reason || "unknown");
      }
      const znote = $("detach-zstd-note");
      const sample = zstd.sample;
      if (!zstd.available) {
        znote.className = "warn-line";
        znote.hidden = false;
        znote.innerHTML = "<b>需要 zstd：</b>安装解压组件后点“手动设置”；没有解压组件时，无法完整读取压缩的会话记录，也不会生成不完整的交接包。" +
          `<div class="inline-actions" style="margin-top:6px"><code>winget install --id Facebook.Zstandard -e</code>` +
          `<button class="btn ghost" id="btn-zstd-manual" type="button">手动设置</button></div>`;
        $("btn-zstd-manual").addEventListener("click", () => {
          $("zstd-manual-wrap").hidden = false;
          $("detach-zstd").focus();
        });
      } else if (sample && sample.status === "available") {
        znote.className = "note-line ok";
        znote.hidden = false;
        znote.innerHTML = `<b>压缩样本：</b>${esc(sample.session_id)} · ${esc(String(sample.record_count))} 行 · 解压成功`;
      } else if (sample && sample.status && sample.status !== "available") {
        znote.className = "warn-line";
        znote.hidden = false;
        znote.innerHTML = `<b>压缩样本失败：</b>${esc(sample.reason || sample.status)}${sample.detail ? " · " + esc(sample.detail) : ""}`;
      } else {
        znote.hidden = true;
      }
      const limits = (data.limitations || []).filter((item) => typeof item === "string");
      const boundary = limits.filter(isCodexBoundaryLimitation);
      const errors = limits.filter((item) => !isCodexBoundaryLimitation(item));
      if (!boundary.some((item) => item.includes("item_json") || item.includes("仅解压"))) {
        boundary.push("压缩 rollout 只解压读取，结构以 thread_items.item_json 为准。");
      }
      const infoList = $("detach-codex-limitations");
      if (infoList) {
        infoList.innerHTML = boundary.length
          ? "<b>只读边界：</b>" + boundary.slice(0, 6).map((item) => `<div>${esc(item)}</div>`).join("")
          : "没有额外来源限制。";
      }
      const note = $("detach-codex-note");
      if (errors.length) {
        note.hidden = false;
        note.className = "warn-line";
        const heading = data.available === false ? "<b>来源不可用：</b>" : "<b>读取失败 / 提示：</b>";
        note.innerHTML = heading + errors.slice(0, 6).map((item) => `<div>${esc(item)}</div>`).join("");
      } else {
        note.hidden = true;
      }
      renderDetachSessions("codex", data);
    } else if (source === "cursor" || source === "antigravity") {
      const homeInput = $(detachHomeInputId(source));
      if (homeInput && !homeInput.value.trim() && data.home) homeInput.value = data.home;
      if (source === "cursor" && $("detach-cursor-cli-home") && !$("detach-cursor-cli-home").value.trim() && data.cursor_cli_home) {
        $("detach-cursor-cli-home").value = data.cursor_cli_home;
      }
      const limits = (data.limitations || []).filter((item) => typeof item === "string");
      const techLimits = $("detach-" + source + "-limitations");
      if (techLimits) {
        techLimits.innerHTML = limits.length
          ? "<b>来源限制：</b>" + limits.slice(0, 8).map((item) => `<div>${esc(item)}</div>`).join("")
          : "只读读取本地会话文件，不修改源存储；未能记录的系统提示词保持 missing。";
      }
      const note = $("detach-" + source + "-note");
      if (note) {
        note.className = "warn-line";
        if (data.available === false) {
          note.hidden = false;
          note.innerHTML = "<b>来源不可用：</b>" + ((limits.length ? limits : ["没有找到本地会话目录。"]).slice(0, 6).map((item) => `<div>${esc(item)}</div>`).join(""));
        } else if (source === "cursor" && data.source_layer === "agent_transcripts_jsonl") {
          note.hidden = false;
          note.className = "note-line info";
          note.innerHTML = "<b>回退来源：</b>当前读取 Cursor CLI agent-transcripts JSONL，保真度会如实标记 source_layer=agent_transcripts_jsonl。";
        } else if (source === "antigravity" && data.summary_db_found === false) {
          note.hidden = false;
          note.className = "note-line info";
          note.innerHTML = "<b>回退来源：</b>未找到 conversation_summaries.db，按 brain 目录 transcript 枚举（summary_db_missing）。";
        } else {
          note.hidden = true;
          note.innerHTML = "";
        }
      }
      renderDetachSessions(source, data);
    }
    updateDetachSelectionUi(source);
  }

  async function refreshDetachEnv(source) {
    try {
      const body = { source };
      if (source === "claude") {
        const home = $("detach-claude-home").value.trim();
        if (home) body.claude_home = home;
      } else if (source === "codex") {
        const home = $("detach-codex-home").value.trim();
        if (home) body.codex_home = home;
        const zstd = $("detach-zstd").value.trim();
        if (zstd) body.zstd = zstd;
      } else if (source === "cursor") {
        const home = $("detach-cursor-home").value.trim();
        if (home) body.cursor_home = home;
        const cli = $("detach-cursor-cli-home").value.trim();
        if (cli) body.cursor_cli_home = cli;
      } else if (source === "antigravity") {
        const home = $("detach-antigravity-home").value.trim();
        if (home) body.antigravity_home = home;
      } else if (source === "trae") {
        const repo = $("detach-trae-repo").value.trim();
        if (repo) body.repo = repo;
      }
      const busyText = source === "trae"
        ? "正在读取 TRAE 采集状态…"
        : "正在读取 " + source + " 会话…";
      const data = await withBusy(busyText, () => api("passport/detach-env", body));
      S.detach.env[source] = data;
      if (source === "trae") {
        const note = $("detach-trae-collected-note");
        if (note) {
          note.hidden = true;
          note.innerHTML = "";
        }
        renderTraeEnv(data);
        const stats = data.stats || {};
        toast("已刷新 TRAE 采集状态（" + Number(stats.sessions || 0) + " 个会话）");
      } else {
        renderDetachEnv(source, data);
        const allRows = data.sessions || [];
        const visibleRows = detachNoisySource(source) ? allRows.filter((item) => item.visible !== false).length : allRows.length;
        const hiddenRows = allRows.length - visibleRows;
        toast("已刷新 " + source + " 会话（可见 " + visibleRows + " 条" + (hiddenRows ? "，隐藏 " + hiddenRows + " 条" : "") + "）");
      }
    } catch (error) {
      if (source === "trae") {
        const note = $("detach-trae-collected-note");
        if (note) {
          note.hidden = false;
          note.innerHTML = `<b>读取 TRAE 采集状态失败：</b>${esc(error.code || "error")} · ${esc(error.message)}`;
        }
      } else {
        const note = $("detach-" + source + "-note") || $(source === "claude" ? "detach-claude-note" : "detach-codex-note");
        if (note) {
          note.className = "warn-line";
          note.hidden = false;
          note.innerHTML = `<b>探测失败：</b>${esc(error.code || "error")} · ${esc(error.message)}`;
        }
      }
    }
  }

  function fmtTime(value) {
    if (!value) return "—";
    return String(value).replace("T", " ").replace(/\.\d+/, "").replace(/([+-]\d{2}:\d{2}|Z)$/, "").slice(0, 19);
  }

  function renderDetachTimeline(job) {
    const steps = {};
    ((job && job.steps) || []).forEach((step) => { if (step && step.name) steps[step.name] = step; });
    const current = (job && job.state) || "";
    const stateLabels = { pending: "等待中", running: "进行中", done: "已完成", failed: "失败", interrupted: "已中断" };
    const stateNames = {
      probing: "读取来源", snapshotting: "记录代码现场", parsing: "整理对话",
      verifying: "检查交接包", published: "已完成", failed: "失败", interrupted: "已中断",
    };
    $("detach-timeline").innerHTML = DETACH_STAGES.map(([name, label]) => {
      const step = steps[name];
      let state = step ? step.state : "pending";
      if (!step && current === name) state = "running";
      if (current === "failed" || current === "interrupted") {
        if (!step && DETACH_STAGES.findIndex((item) => item[0] === name) < DETACH_STAGES.findIndex((item) => item[0] === current)) state = "done";
      }
      const when = step ? (step.finished_at || step.started_at || "") : "";
      return `<div class="detach-step ${esc(state)}"><b>${esc(label)}</b><span>${esc(stateLabels[state] || state)}</span>${when ? `<span class="ts">${esc(fmtTime(when))}</span>` : ""}</div>`;
    }).join("");
    let hint = "等待任务开始。";
    if (job) {
      const first = (job.steps || [])[0] || {};
      const started = first.started_at ? new Date(first.started_at).getTime() : S.detach.startedAt;
      const elapsed = started ? Math.max(0, Math.round((Date.now() - started) / 1000)) : 0;
      hint = "当前状态：" + (stateNames[job.state] || job.state || "—") + " · 开始 " + fmtTime(first.started_at) + " · 已耗时 " + elapsed + " 秒";
    }
    $("detach-run-hint").textContent = hint;
  }

  function stopDetachPolling() {
    if (S.detach.pollTimer) clearInterval(S.detach.pollTimer);
    if (S.detach.discoverTimer) clearInterval(S.detach.discoverTimer);
    if (S.detach.elapsedTimer) clearInterval(S.detach.elapsedTimer);
    S.detach.pollTimer = null;
    S.detach.discoverTimer = null;
    S.detach.elapsedTimer = null;
  }

  async function pollDetachState() {
    if (!S.detach.jobId) return;
    try {
      const data = await api("passport/detach-state", { job_id: S.detach.jobId });
      S.detach.job = data.job;
      renderDetachTimeline(data.job);
      if (data.job && DETACH_TERMINAL.includes(data.job.state)) {
        if (S.detach.pollTimer) clearInterval(S.detach.pollTimer);
        S.detach.pollTimer = null;
      }
    } catch (_) {
      /* keep the last observed state; the start response is authoritative */
    }
  }

  function startDetachPolling() {
    stopDetachPolling();
    S.detach.discoverTimer = setInterval(async () => {
      if (S.detach.jobId) return;
      try {
        const data = await api("passport/detach-jobs", {});
        const wantedOut = $("detach-out").value.trim().toLowerCase();
        const wantedSession = S.detach.selected.length ? S.detach.selected[0].session_id : "";
        const active = (data.jobs || []).find((item) => {
          if (DETACH_TERMINAL.includes(item.state)) return false;
          const sameOut = wantedOut && String(item.out || "").toLowerCase() === wantedOut;
          const sameSession = wantedSession && (item.source || {}).session_id === wantedSession;
          return Boolean(sameOut || sameSession);
        });
        if (active) {
          S.detach.jobId = active.job_id;
          pollDetachState();
          S.detach.pollTimer = setInterval(pollDetachState, 800);
        }
      } catch (_) { /* the start response may arrive before discovery */ }
    }, 500);
    S.detach.elapsedTimer = setInterval(() => {
      if (S.detach.job) renderDetachTimeline(S.detach.job);
    }, 1000);
  }

  const FRIENDLY_ERRORS = {
    lock_stale: {
      what: "上一次交接任务可能未正常结束",
      why: "系统发现了未正常结束的任务记录，旧任务可能仍在写入。",
      next: "请确认之前的生成任务已经停止，再重新生成；系统不会无条件强制接管。",
    },
    detach_locked: {
      what: "同一会话正在生成另一个交接包",
      why: "上一次生成任务仍在运行，系统禁止重复生成以免互相覆盖。",
      next: "等待当前任务完成后再试。",
    },
    source_unavailable: {
      what: "暂时无法读取该来源的会话",
      why: "来源目录不存在、无法访问，或没有可读取的会话记录。",
      next: "检查来源目录或连接状态后刷新会话列表，再重新生成。",
    },
    missing_stop_event: {
      what: "这轮对话缺少 AI 的最终回复，已保留可用内容",
      why: "原始会话记录中这一轮没有找到 AI 的最终回复。",
      next: "可以继续交接；如需完整轮次，请回到原工具补全对话后再生成。",
    },
    project_mismatch: {
      what: "所选项目与交接材料不匹配",
      why: "材料记录的项目身份与当前所选项目不一致，为避免混入错误项目内容已阻止合并。",
      next: "重新选择正确的代码项目，或移除不匹配的补充材料。",
    },
    project_identity_mismatch: {
      what: "所选项目与交接包不匹配，请重新选择项目",
      why: "交接包记录的项目身份与当前所选项目不一致。",
      next: "重新选择与交接包对应的代码项目后再继续。",
    },
    project_unknown: {
      what: "无法确认交接材料的项目归属",
      why: "补充材料没有可比较的项目信息，无法确认是否属于当前项目。",
      next: "确认材料确实属于当前项目后再选择“仍然合并”，否则取消合并。",
    },
    budget_exceeded: {
      what: "必须保留的内容超过长度限制",
      why: "锁定或必选内容的总长度超过了初始内容长度限制。",
      next: "调整“自定义保留内容”，或提高初始内容长度限制后重试。",
    },
    mcp_unavailable: {
      what: "AI 暂时无法自动查询历史记录",
      why: "历史检索连接未配置、不可用或服务启动失败。",
      next: "检查历史检索连接（MCP）后重试；不影响本次交接包生成。",
    },
    mcp_error: {
      what: "AI 暂时无法自动查询历史记录",
      why: "历史检索连接未配置、不可用或服务启动失败。",
      next: "检查历史检索连接（MCP）后重试。",
    },
    output_not_empty: {
      what: "保存位置已有其他文件",
      why: "交接包只能保存到新文件夹或空文件夹，已有文件不会被覆盖。",
      next: "换一个新的空文件夹，或先把旧文件夹移走。",
    },
    bad_output: {
      what: "保存位置不可用",
      why: "这个位置不是文件夹，或位于来源会话目录 / 代码项目目录内。",
      next: "换一个新的空文件夹作为保存位置。",
    },
    repo_mismatch: {
      what: "所选代码项目与会话记录不匹配",
      why: "会话记录的项目目录或 Git 地址与所选项目不一致。",
      next: "重新选择与会话对应的代码项目，或取消不匹配的会话。",
    },
    zstd_backend_unavailable: {
      what: "无法完整读取压缩的会话记录",
      why: "当前缺少可用的解压组件，系统不会生成不完整的交接包。",
      next: "安装或指定 zstd 解压组件后再生成。",
    },
    existing_output_invalid: {
      what: "这个位置已有无法通过检查的交接包",
      why: "同一会话、同一保存位置存在旧记录，但交接包检查没有通过。",
      next: "换一个新的保存位置重新生成。",
    },
    lock_unwritable: {
      what: "无法记录任务状态",
      why: "应用运行目录或任务记录目录不可写。",
      next: "检查目录权限或磁盘空间后重试。",
    },
    bad_session: {
      what: "还没有选择要交出的会话",
      why: "未勾选会话，或会话编号无效。",
      next: "先勾选要交出的会话。",
    },
    paste_empty: {
      what: "还没有可交出的对话内容",
      why: "粘贴框是空的。",
      next: "粘贴对话文本或点“读取剪贴板”后再生成。",
    },
  };

  function friendlyErrorInfo(error) {
    const code = error && error.code ? String(error.code) : "";
    if (FRIENDLY_ERRORS[code]) return FRIENDLY_ERRORS[code];
    if (code === "validation") {
      return {
        what: error.message || "当前条件还不满足",
        why: "生成交接包前还有必填内容没有完成。",
        next: "按提示调整后再生成。",
      };
    }
    return {
      what: (error && error.message) || "操作没有完成",
      why: "本地后端返回了错误，当前操作没有完成。",
      next: "请展开下方“技术详情”查看原始信息，或调整选择后重试。",
    };
  }

  function rawErrorDetail(error) {
    let detail = (error && error.detail) || "";
    if (!detail) return "";
    try {
      const parsed = JSON.parse(detail);
      if (parsed && typeof parsed === "object") return JSON.stringify(parsed, null, 2);
    } catch (_) { /* keep raw detail */ }
    return String(detail);
  }

  function renderErrorDetails(error, job) {
    const rows = [];
    if (error && error.code) rows.push(["错误代码", error.code]);
    if (error && error.message) rows.push(["原始信息", error.message]);
    if (job && job.job_id) rows.push(["任务编号", job.job_id]);
    if (job && job.state) rows.push(["任务状态", job.state]);
    const detail = rawErrorDetail(error);
    if (detail) rows.push(["详细信息", detail]);
    if (job && job.temp_out) rows.push(["临时位置", job.temp_out]);
    if (!rows.length) return "";
    return `<details class="fold-card error-tech" style="margin-top:8px"><summary>技术详情</summary><div class="kv-grid">` +
      rows.map(([key, value]) => `<div class="kv"><span>${esc(key)}</span><b class="mono" style="white-space:pre-wrap">${esc(value)}</b></div>`).join("") +
      `</div></details>`;
  }

  function friendlyErrorHtml(error) {
    const info = friendlyErrorInfo(error || {});
    return `<b>${esc(info.what)}</b>` +
      `<div class="hint" style="margin-top:5px"><b>为什么无法继续：</b>${esc(info.why)}</div>` +
      `<div class="hint" style="margin-top:3px"><b>接下来怎么做：</b>${esc(info.next)}</div>` +
      renderErrorDetails(error, null);
  }

  function showFriendlyError(node, error) {
    if (!node) return;
    node.hidden = false;
    node.innerHTML = friendlyErrorHtml(error);
  }

  function showDetachError(error, job) {
    const box = $("detach-error");
    box.hidden = false;
    const info = friendlyErrorInfo(error || {});
    box.innerHTML = `<b>${esc(info.what)}</b>` +
      `<div class="hint" style="margin-top:5px"><b>为什么无法继续：</b>${esc(info.why)}</div>` +
      `<div class="hint" style="margin-top:3px"><b>接下来怎么做：</b>${esc(info.next)}</div>` +
      renderErrorDetails(error, job);
    setPill($("detach-pill"), "bad", "失败");
    if (error && error.code === "output_not_empty") {
      $("detach-out-wrap").hidden = false;
      const input = $("detach-out");
      input.focus();
      input.select();
      input.scrollIntoView({ block: "center", behavior: "smooth" });
    }
  }

  function downloadText(name, text, mime) {
    if (!text) {
      toast("没有可导出的内容。");
      return;
    }
    const blob = new Blob([text], { type: (mime || "text/plain") + ";charset=utf-8" });
    const link = document.createElement("a");
    link.href = URL.createObjectURL(blob);
    link.download = name;
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(link.href), 1000);
  }

  function renderDetachDrafts(result) {
    const box = $("detach-drafts");
    if (box) box.hidden = true;
    return;
    const drafts = (result && result.drafts) || {};
    const banner = $("detach-drafts-banner");
    const details = $("detach-drafts-details");
    const skipped = $("detach-drafts-skipped");
    if (drafts.status !== "draft") {
      box.hidden = false;
      if (banner) banner.textContent = "";
      if (details) details.hidden = true;
      if (skipped) {
        skipped.hidden = false;
        if (drafts.status === "failed" || drafts.status === "skipped") {
          const reason = drafts.reason || drafts.error || "";
          skipped.textContent = "本次未能自动提取开发记忆草稿，不影响交接。" + (reason ? "（" + reason + "）" : "");
        } else {
          skipped.textContent = "当前来源未生成开发记忆草稿。";
        }
      }
      return;
    }
    const summary = drafts.summary || {};
    const document = (result && result.drafts_document) || {};
    const taskCount = Number(summary.task_candidates || 0);
    const decisionCount = Number(summary.decision_candidates || 0);
    const ruleCount = Number(summary.rule_candidates || 0);
    if (banner) {
      banner.textContent = `✓ 已提取开发记忆草稿　${taskCount} 项任务 · ${decisionCount} 项决策 · ${ruleCount} 条规则`;
      banner.hidden = false;
    }
    if (skipped) skipped.hidden = true;
    if (details) {
      details.hidden = false;
      details.open = false;
    }
    $("detach-drafts-summary").innerHTML =
      `规则版本 ${esc(document.rules_version || "—")} · 扫描消息 ${esc(String(summary.messages_scanned || 0))} 条`
      + ` · 任务候选 ${esc(String(taskCount))} · 决策候选 ${esc(String(decisionCount))} · 规则候选 ${esc(String(ruleCount))}`;
    const labels = { task: "任务", decision: "决策", rule: "规则" };
    const kinds = { current: "当前", next: "下一步", superseded: "已被改口" };
    const items = document.items || [];
    $("detach-drafts-items").innerHTML = items.length ? items.map((item) => {
      const evidence = (item.evidence || [])[0] || {};
      const meta = [item.confidence || "", kinds[item.task_kind] || "", item.kind === "decision" ? item.status : ""].filter(Boolean).join(" · ");
      return `<div class="draft-item">
        <div class="draft-item-head"><label class="check-line"><input class="draft-pick" type="checkbox" data-id="${esc(item.id || "")}" checked>选择</label><span class="pill warn">${esc(labels[item.kind] || item.kind || "草稿")}</span><b>${esc(item.id || "")}</b><span class="hint">${esc(meta)}</span></div>
        <div class="draft-text">${esc(item.text || "")}</div>
        ${item.rationale ? `<div class="hint">理由：${esc(item.rationale)}</div>` : ""}
        <div class="hint">证据：line ${esc(String(evidence.line == null ? "—" : evidence.line))} · ${esc(evidence.record_type || evidence.payload_type || "—")} · ${esc(evidence.role || "—")} · <code>${esc(evidence.quote || "")}</code></div>
      </div>`;
    }).join("") : `<div class="hint">没有达到阈值的候选；不代表没有任务，只代表规则未命中。</div>`;
    const limitations = drafts.limitations || ((result && result.drafts_document) || {}).limitations || [];
    $("detach-drafts-limitations").hidden = !limitations.length;
    $("detach-drafts-limitations").innerHTML = limitations.length
      ? "<b>草稿限制：</b>" + limitations.map((item) => `<div>${esc(item)}</div>`).join("")
      : "";
    box.hidden = false;
  }

  function selectedDraftDocument() {
    const result = (S.detach.job && S.detach.job.result) || {};
    const source = result.drafts_document || {};
    const ids = Array.from(
      document.querySelectorAll("#detach-drafts-items .draft-pick:checked")
    ).map((input) => input.dataset.id);
    if (!ids.length) {
      toast("先选择至少一条草稿。");
      return null;
    }
    const items = (source.items || []).filter((item) => ids.includes(item.id));
    const counts = { task: 0, decision: 0, rule: 0 };
    items.forEach((item) => { if (counts[item.kind] != null) counts[item.kind] += 1; });
    return {
      ...source,
      items,
      summary: {
        ...(source.summary || {}),
        task_candidates: counts.task,
        decision_candidates: counts.decision,
        rule_candidates: counts.rule,
        items: items.length,
      },
      selection: { ids, count: items.length },
    };
  }

  function draftMarkdown(documentData) {
    const summary = documentData.summary || {};
    const source = documentData.source || {};
    const lines = [
      "# 开发记忆草稿：任务 / 决策 / 规则",
      "",
      "> 这些是规则提取的草稿，未确认，不是正式开发记忆，不会自动替代任务或决策记录。",
      "",
      `- 规则版本：${documentData.rules_version || "—"}`,
      `- 来源：${source.kind || "—"} / ${source.session_id || "—"}`,
      `- 任务候选：${summary.task_candidates || 0}`,
      `- 决策候选：${summary.decision_candidates || 0}`,
      `- 规则候选：${summary.rule_candidates || 0}`,
      "",
    ];
    const groups = [["task", "任务候选"], ["decision", "决策候选"], ["rule", "规则候选"]];
    const labels = { current: "当前", next: "下一步", superseded: "已被改口" };
    groups.forEach(([kind, title]) => {
      const items = (documentData.items || []).filter((item) => item.kind === kind);
      if (!items.length) return;
      lines.push(`## ${title}`, "");
      items.forEach((item) => {
        const meta = [item.confidence || "", labels[item.task_kind] || "", item.kind === "decision" ? item.status : ""].filter(Boolean).join(" · ");
        lines.push(`### ${item.id}（${meta}）`, "", item.text || "");
        if (item.rationale) lines.push(`- 理由：${item.rationale}`);
        (item.evidence || []).forEach((evidence) => {
          lines.push(`- 证据：line ${evidence.line == null ? "—" : evidence.line} · ${evidence.record_type || evidence.payload_type || "—"} · ${evidence.role || "—"} · \`${evidence.quote || ""}\``);
        });
        lines.push("");
      });
    });
    const limitations = documentData.limitations || [];
    if (limitations.length) {
      lines.push("## 限制", "");
      limitations.forEach((item) => lines.push(`- ${item}`));
      lines.push("");
    }
    return lines.join("\n").replace(/\n+$/, "\n");
  }

  const DETACH_WARNING_TEXT = {
    already_detached_elsewhere: "这个会话之前已经生成过一份交接包；本次是另一份副本，不是覆盖。",
    identity_source_metadata_only: "原 agent 的身份信息不完整，只能确认它来自哪个会话。",
    agent_id_generated: "交接包里的 agent_id 是新生成的，不是原 agent 的身份延续。",
    identity_metadata_only: "身份层只有来源元数据。",
    messages_not_full: "对话内容只还原了一部分。",
    conversation_partial: "会话正文不完整。",
    runtime_git_incomplete: "代码现场不完整。",
    runtime_git_missing: "没有拿到代码现场。",
    runtime_env_names_only: "只记录了环境变量名，没有记录变量值。",
    system_prompt_missing: "没有拿到原 agent 的系统提示词。",
    model_unknown: "无法确定原来用的是哪个模型。",
    memory_missing: "没有任务、决策和证据。",
    policy_missing: "没有规则与交接检查设置。",
    runtime_dependencies_unavailable: "没有扫描依赖清单。",
    runtime_processes_unavailable: "没有进程信息。",
    runtime_open_files_unavailable: "没有打开文件信息。",
    runtime_terminal_unavailable: "没有终端会话信息。",
    memory_task_unavailable: "没有任务记录。",
    memory_decisions_unavailable: "没有决策记录。",
    memory_evidence_unavailable: "没有证据记录。",
    policy_rules_unavailable: "没有规则记录。",
    policy_guard_unavailable: "没有交接规则检查设置。",
    source_probe_limitations: "源会话里还有未能解析的记录，详见技术详情。",
    not_full_agent_transfer: "这不是一次全量转移。",
    trae_hook_capture_partial: "TRAE 自动采集只记录用户输入与 AI 最终回复；工具调用、审批、系统提示词、模型信息未采集。",
    trae_hook_incomplete_turns: "存在只有用户输入、缺少 AI 最终回复的未完成轮次；没有编造缺失回复。",
    trae_hook_duplicate_turns: "检测到可能因重新生成产生的重复轮次；两组原文都保留并已标记。",
    trae_project_attribution_unverified: "所选项目与会话记录的项目目录未完成匹配核验；交接包已如实标注。",
    trae_hook_db_changed_during_read: "读取期间 TRAE 采集记录发生了变化；交接包使用本次读取到的内容。",
    trae_current_repo_snapshot: "代码现场是生成交接包时的当前项目状态，不代表历史对话发生时的项目状态。",
    trae_collector_policy_restricted: "当前 TRAE 采集授权 / 隐私设置限制了部分内容采集（例如暂停或关闭保存）；已遵守该设置。",
    disk_only_no_conversation: "该模式已停用，不会编造对话或决策。",
    lock_auto_recovered: "上一次任务未正常结束；已确认旧进程退出并自动恢复，无需手动处理。",
    lock_forced: "上一次任务未正常结束；已按你的确认继续生成。",
    overlay_project_unknown: "补充材料没有可比较的项目信息，已按你的确认继续合并。",
  };

  function detachLayerValue(fidelity, key) {
    if (fidelity && fidelity[key]) return fidelity[key];
    const layerKey = key === "messages" ? "conversation" : key;
    const layer = fidelity && fidelity.layers && fidelity.layers[layerKey];
    return layer ? layer.status : "missing";
  }

  function detachFidelityText(key, value) {
    const labels = {
      identity: { full: "完整", source: "来自源会话记录", source_metadata_only: "只有来源信息", partial: "部分", missing: "没有" },
      messages: { full: "完整还原", partial: "部分还原", missing: "没有" },
      tool_calls: { full: "完整", partial: "部分", missing: "没有" },
      runtime_git: { full: "完整", partial: "部分", missing: "没有", unavailable: "没有" },
      runtime_env: { full: "完整", names_only: "只有变量名", missing: "没有" },
      system_prompt: { full: "完整", partial: "部分", missing: "没有" },
      model: { known: "已知", full: "已知", unknown: "无法确定", missing: "无法确定" },
      memory: { full: "完整", partial: "部分", missing: "没有" },
      policy: { full: "完整", partial: "部分", missing: "没有" },
    };
    return (labels[key] && labels[key][value]) || value || "未记录";
  }

  function detachMissingLabels(fidelity) {
    const labels = [];
    if (detachLayerValue(fidelity, "identity") !== "full") labels.push("完整的 agent 身份");
    if (detachLayerValue(fidelity, "messages") !== "full") labels.push("完整的对话内容");
    if (detachLayerValue(fidelity, "runtime_git") !== "full") labels.push("代码现场");
    if (detachLayerValue(fidelity, "system_prompt") !== "full") labels.push("系统提示词");
    if (detachLayerValue(fidelity, "model") !== "known" && detachLayerValue(fidelity, "model") !== "full") labels.push("模型信息");
    if (detachLayerValue(fidelity, "memory") !== "full") labels.push("任务/决策/证据");
    if (detachLayerValue(fidelity, "policy") !== "full") labels.push("规则/守卫");
    return Array.from(new Set(labels));
  }

  function detachWarningText(code, data) {
    if (code === "already_detached_elsewhere" && data && data.existing && data.existing.passport) {
      return `这个会话之前已经生成过一份交接包：${data.existing.passport}。本次是另一份副本，不是覆盖。`;
    }
    return DETACH_WARNING_TEXT[code] || "";
  }

  function renderDetachWarnings(job, data) {
    const raw = Array.from(new Set([
      ...((job && job.warnings) || []),
      ...((data && data.warnings) || []),
    ]));
    const friendly = [];
    raw.forEach((code) => {
      const text = detachWarningText(code, data);
      if (text && !friendly.includes(text)) friendly.push(text);
    });
    if (data && data.existing && data.existing.passport && !raw.includes("already_detached_elsewhere")) {
      const text = detachWarningText("already_detached_elsewhere", data);
      if (text && !friendly.includes(text)) friendly.unshift(text);
    }
    if (!friendly.length && raw.length) friendly.push("还有若干技术提示，展开“技术详情”查看。");
    return { friendly, raw };
  }

  function renderDetachResult(job, data) {
    const result = (data && data.result) || (job && job.result) || {};
    const jobState = (job && job.state) || (data && data.state) || "";
    const failed = ["failed", "interrupted"].includes(jobState);
    $("detach-result").hidden = false;
    setPill($("detach-pill"), failed ? "bad" : "ok", failed ? "未完成" : "已生成");
    const hashes = result.source_hashes || {};
    const unchanged = hashes.unchanged;
    const fidelity = result.fidelity || {};
    const full = result.full_agent_transfer === true;
    const missing = detachMissingLabels(fidelity);
    const repoValue = (S.detach && S.detach.lastAttemptOpts && S.detach.lastAttemptOpts.repo) ||
      (S.detach && S.detach.selected && S.detach.selected[0] && S.detach.selected[0].project_path) ||
      ($("detach-repo") ? $("detach-repo").value.trim() : "");
    const projectName = String(result.project_name || basename(repoValue) || "当前项目");
    const factRows = [
      ["交接包位置", result.passport || "—"],
      ["能否全量转移", full ? "可以" : "不可以，有关键内容没带过来"],
      ["还原情况", `身份：${detachFidelityText("identity", detachLayerValue(fidelity, "identity"))}；对话：${detachFidelityText("messages", detachLayerValue(fidelity, "messages"))}；工具调用：${detachFidelityText("tool_calls", detachLayerValue(fidelity, "tool_calls"))}`],
      ["没带过来的内容", missing.length ? missing.join("、") : "没有关键缺失"],
      ["对话轮数", `${result.turn_count == null ? "—" : result.turn_count} 轮`],
      ["工具调用", `${result.tool_call_count == null ? "—" : result.tool_call_count} 次`],
      ["原始会话记录", unchanged === true ? "没有被修改" : unchanged === false ? "已发生变化" : "未验证"],
    ];
    if (result.capture_method === "trae_hook") {
      factRows.push(["采集方式", "TRAE 自动采集（保留原始消息、事件时间与来源记录）"]);
      factRows.push(["项目归属核验", result.project_attribution === "verified" ? "已核验（与所选项目匹配）" : "未核验（请查看警告）"]);
      const traeStats = result.trae_hook_stats || {};
      if (traeStats.user_messages != null) {
        factRows.push([
          "采集统计",
          `用户消息 ${traeStats.user_messages} 条 · 助手回复 ${traeStats.assistant_replies} 条 · 未完成轮次 ${traeStats.incomplete_turns} 轮`,
        ]);
      }
    } else if (result.disk_only === true) {
      factRows.push(["采集方式", "已采集会话"]);
    }
    keysGrid($("detach-result-facts"), factRows);

    const summary = $("detach-result-summary");
    const savedParts = [];
    const messageCount = result.message_count != null ? result.message_count : (result.trae_hook_stats && result.trae_hook_stats.message_count);
    if (messageCount != null) savedParts.push(`${messageCount} 条对话消息`);
    const toolCount = result.tool_record_count != null ? result.tool_record_count : result.tool_call_count;
    if (toolCount != null) savedParts.push(`${toolCount} 条工具记录`);
    const gitSaved = !!(S.detach && S.detach.lastAttemptOpts && S.detach.lastAttemptOpts.capture_git) || result.snapshot_origin === "current_repo_snapshot";
    if (gitSaved) savedParts.push("当前代码修改");
    const summaryParts = [];
    if (failed) {
      summaryParts.push(`交接包未完成 · ${projectName}`);
    } else {
      summaryParts.push(`交接包已生成 · ${projectName} · 保存位置：${result.passport || "—"}`);
    }
    if (savedParts.length) summaryParts.push(`已保存 ${savedParts.join("、")}。`);
    if (!full && !failed) summaryParts.push("部分内容未包含，请查看下方说明后再接手。");
    if (data && data.existing && data.existing.passport && !failed) {
      summaryParts.push("这个会话之前已有一份交接包，本次是另一份副本。");
    }
    summary.textContent = summaryParts.join(" ");

    const meaning = [];
    if (!full) meaning.push("这不是全量转移。新 agent 能查看已带走的对话和工具记录，但不能完全还原原来的工作现场。");
    if (detachLayerValue(fidelity, "runtime_git") !== "full") meaning.push("没有完整的代码现场：接手前需要先准备目标仓库。");
    if (detachLayerValue(fidelity, "system_prompt") !== "full") meaning.push("没有系统提示词：新 agent 的行为可能与原来不同。");
    if (detachLayerValue(fidelity, "model") !== "known" && detachLayerValue(fidelity, "model") !== "full") meaning.push("无法确认原来用的模型，不能保证新旧 agent 是同一个模型。");
    if (detachLayerValue(fidelity, "messages") !== "full") meaning.push("对话只还原了一部分，关键结论请对照技术详情里的报告。");
    if (detachLayerValue(fidelity, "identity") !== "full") meaning.push("原 agent 的身份信息不完整，只能确认它来自哪个会话。");
    if (detachLayerValue(fidelity, "runtime_env") === "names_only") meaning.push("环境变量只记录了名字，没有记录值。");
    if (!meaning.length) meaning.push("关键现场已完整带走，可以开始接手。");
    const meaningNode = $("detach-result-meaning");
    meaningNode.hidden = false;
    meaningNode.className = full ? "hint" : "warn-line";
    meaningNode.innerHTML = meaning.map((item) => `<div>${esc(item)}</div>`).join("");

    const warningInfo = renderDetachWarnings(job, data);
    $("detach-result-warnings").hidden = !warningInfo.friendly.length;
    $("detach-result-warnings").innerHTML = warningInfo.friendly.length
      ? "<b>需要注意：</b>" + warningInfo.friendly.slice(0, 8).map((item) => `<div>${esc(item)}</div>`).join("")
      : "";

    const technicalRows = [
      ["passport_id", result.passport_id || "—"],
      ["job_id", job ? job.job_id : (data && data.job_id) || "—"],
      ["报告", result.report_path || "—"],
      ["full_agent_transfer", String(full)],
      ["identity", detachLayerValue(fidelity, "identity")],
      ["messages", detachLayerValue(fidelity, "messages")],
      ["tool_calls", detachLayerValue(fidelity, "tool_calls")],
      ["runtime_git", detachLayerValue(fidelity, "runtime_git")],
      ["system_prompt", detachLayerValue(fidelity, "system_prompt")],
      ["model", detachLayerValue(fidelity, "model")],
      ["runtime_env", detachLayerValue(fidelity, "runtime_env")],
      ["memory", detachLayerValue(fidelity, "memory")],
      ["policy", detachLayerValue(fidelity, "policy")],
    ];
    if (result.turn_source) technicalRows.push(["turn_source", `${result.turn_source} · ${result.attribution || "unverified"}`]);
    if (result.capture_method) technicalRows.push(["capture_method", result.capture_method]);
    if (result.project_attribution) technicalRows.push(["project_attribution", String(result.project_attribution)]);
    if (result.trae_hook_stats) technicalRows.push(["trae_hook_stats", JSON.stringify(result.trae_hook_stats)]);
    if (result.disk_only !== undefined) technicalRows.push(["disk_only", String(result.disk_only)]);
    if (warningInfo.raw.length) technicalRows.push(["原始警告", warningInfo.raw.join(", ")]);
    keysGrid($("detach-result-technical-facts"), technicalRows);
    $("btn-detach-cleanup").hidden = !failed;
    $("btn-detach-retry").hidden = true;
    $("detach-retry-actions").hidden = true;
    $("btn-detach-continue").hidden = failed || !result.passport;
    $("btn-detach-open").hidden = failed || !result.passport;
    $("btn-detach-copy").hidden = failed || !result.passport;
    renderDetachDrafts(result);
  }

  async function startDetach(overrides) {
    if (S.detach.running) return;
    const isRetry = Boolean(overrides && typeof overrides === "object");
    const opts = isRetry ? overrides : {};
    if (!isRetry) S.detach.lastAttemptOpts = {};
    const source = detachSource();
    const traeMode = source === "trae" ? currentTraeMode() : "";
    const traeCollected = source === "trae" && traeMode === "collected";
    const traeDiskOnly = false;
    const repoValue = $("detach-repo") ? $("detach-repo").value.trim() : "";
    const handoffValue = $("detach-handoff") ? $("detach-handoff").value.trim() : "";
    syncTraeMirror();
    if (source !== "legacy" && source !== "paste" && !traeDiskOnly && !S.detach.selected.length) {
      showDetachError({
        code: "validation",
        message: traeCollected
          ? "请先勾选至少一个已采集会话；不会静默降级。"
          : "先勾选一个或多个会话。",
      });
      return;
    }
    if (source === "legacy" && !$("detach-bundle").value.trim()) {
      showDetachError({ code: "validation", message: "先选择旧格式交接包文件或目录。" });
      return;
    }
    if (source === "trae" && !repoValue) {
      showDetachError({
        code: "validation",
        message: "TRAE 已采集会话需要先选择代码项目，用于核验会话归属并记录代码现场。",
      });
      return;
    }
    if (traeCollected) {
      const mismatched = S.detach.selected
        .map((entry) => findDetachSession("trae", entry.session_id))
        .filter((item) => item && (item.project_attribution || {}).status === "mismatch");
      if (mismatched.length) {
        showDetachError({
          code: "repo_mismatch",
          message: "已选会话记录的项目目录与当前所选代码项目不一致；请更换项目或取消勾选这些会话。",
        });
        return;
      }
    }
    if (source === "paste" && !$("detach-paste-text").value.trim()) {
      showDetachError({ code: "paste_empty", message: "先粘贴会话文本，或点“读取剪贴板”。" });
      return;
    }
    if (!$("detach-out").value.trim()) {
      showDetachError({ code: "validation", message: "先选择交接包保存位置。" });
      return;
    }
    const body = {
      source,
      out: $("detach-out").value.trim(),
      capture_git: (source === "paste" || source === "trae") ? false : $("detach-capture-git").checked,
      allow_unknown_project: Boolean(opts.allow_unknown_project),
      force_stale: Boolean(opts.force_stale),
      // 草稿提取改为自动执行：Codex 来源在满足条件时由后端自动提取，
      // 失败不影响交接，不写入正式开发记忆，也不占用初始内容长度限制。
      extract_drafts: source === "codex",
      disk_only: traeDiskOnly,
    };
    S.detach.lastAttemptOpts = opts;
    if (source === "trae") body.trae_mode = traeMode;
    if (S.detach.selected.length && (source === "claude" || source === "codex" || source === "cursor" || source === "antigravity" || traeCollected)) {
      body.session_id = S.detach.selected[0].session_id;
      body.session_ids = S.detach.selected.map((entry) => entry.session_id);
    }
    if (source === "claude" && $("detach-claude-home").value.trim()) body.claude_home = $("detach-claude-home").value.trim();
    if (source === "codex" && $("detach-codex-home").value.trim()) body.codex_home = $("detach-codex-home").value.trim();
    if (source === "codex" && $("detach-zstd").value.trim()) body.zstd = $("detach-zstd").value.trim();
    if (source === "cursor") {
      if ($("detach-cursor-home").value.trim()) body.cursor_home = $("detach-cursor-home").value.trim();
      if ($("detach-cursor-cli-home").value.trim()) body.cursor_cli_home = $("detach-cursor-cli-home").value.trim();
    }
    if (source === "antigravity" && $("detach-antigravity-home").value.trim()) {
      body.antigravity_home = $("detach-antigravity-home").value.trim();
    }
    if (source === "legacy") body.bundle = $("detach-bundle").value.trim();
    if (source === "paste") body.paste_text = $("detach-paste-text").value;
    if (source !== "paste" && source !== "legacy") {
      if (repoValue) body.repo = repoValue;
      if (handoffValue) body.handoff = handoffValue;
    }

    S.detach.running = true;
    S.detach.jobId = "";
    S.detach.job = null;
    S.detach.startedAt = Date.now();
    $("detach-error").hidden = true;
    $("detach-result").hidden = true;
    $("detach-retry-actions").hidden = true;
    $("btn-detach-retry").hidden = true;
    $("detach-run").hidden = false;
    $("btn-detach-start").disabled = true;
    setPill($("detach-pill"), "info", "生成中");
    renderDetachTimeline({ state: "probing", steps: [{ name: "probing", state: "running", started_at: new Date().toISOString() }] });
    startDetachPolling();
    const pending = api("passport/detach-start", body);
    try {
      const data = await pending;
      stopDetachPolling();
      if (data.job_id) S.detach.jobId = data.job_id;
      S.detach.job = data.job || S.detach.job;
      renderDetachTimeline(S.detach.job || { state: data.state || "published", steps: [] });
      renderDetachResult(S.detach.job, data);
      setPill($("detach-pill"), "ok", data.already_detached ? "已存在，未重跑" : "已生成");
      $("detach-hint").textContent = data.already_detached
        ? "同一会话、同一输出已有有效交接包，本次没有重跑。"
        : "交接包已生成；可以打开目录或继续检查/接手。";
      if (data.already_detached) toast("交接包已存在并通过检查，本次没有重跑");
      else toast("交接包已生成：" + ((data.result || {}).passport || ""));
      S.detach.lastAttemptOpts = {};
    } catch (error) {
      stopDetachPolling();
      let job = S.detach.job;
      try {
        const parsed = JSON.parse(error.detail || "{}");
        if (parsed && parsed.job_id) {
          S.detach.jobId = parsed.job_id;
          const state = await api("passport/detach-state", { job_id: parsed.job_id });
          job = state.job;
          S.detach.job = job;
          renderDetachTimeline(job);
        }
      } catch (_) { /* no job was created */ }
      if (error.code === "project_unknown" && body.handoff && !body.allow_unknown_project) {
        $("detach-error").hidden = true;
        setPill($("detach-pill"), "neutral", "待确认");
        $("detach-hint").textContent = "补充已有交接材料的项目归属无法确认，请选择是否继续合并。";
        if ($("overlay-unknown-modal")) $("overlay-unknown-modal").hidden = false;
        return;
      }
      if (error.code === "lock_stale" && !body.force_stale) {
        $("detach-error").hidden = true;
        setPill($("detach-pill"), "neutral", "待确认");
        $("detach-hint").textContent = "上一次交接任务可能未正常结束，请确认是否重新生成。";
        if ($("lock-confirm-modal")) $("lock-confirm-modal").hidden = false;
        return;
      }
      showDetachError(error, job);
      $("detach-result").hidden = !(job && job.result);
      if (job && job.result) renderDetachResult(job, null);
      if (job && ["failed", "interrupted"].includes(job.state)) {
        const retryable = !(error && error.retryable === false) && !(job.error && job.error.retryable === false);
        $("detach-retry-actions").hidden = !retryable;
        $("btn-detach-retry").hidden = !retryable;
      }
    } finally {
      S.detach.running = false;
      $("btn-detach-start").disabled = false;
      if ($("detach-run-hint")) {
        $("detach-run-hint").textContent = $("detach-run-hint").textContent || "";
      }
    }
  }

  async function loadDetachJobs() {
    try {
      const data = await api("passport/detach-jobs", {});
      const interrupted = data.interrupted || [];
      const banner = $("detach-interrupted");
      if (!interrupted.length) {
        banner.hidden = true;
        return;
      }
      const latest = interrupted[0];
      banner.hidden = false;
      banner.innerHTML = `<b>发现 ${interrupted.length} 个中断的剥离任务。</b>不会自动重跑。
        <div class="inline-actions"><button class="btn ghost" id="btn-detach-view-interrupted" type="button">查看中断原因</button></div>`;
      $("btn-detach-view-interrupted").addEventListener("click", async () => {
        try {
          const state = await api("passport/detach-state", { job_id: latest.job_id });
          S.detach.jobId = latest.job_id;
          S.detach.job = state.job;
          $("detach-run").hidden = false;
          $("detach-result").hidden = !state.job.result;
          renderDetachTimeline(state.job);
          if (state.job.result) renderDetachResult(state.job, null);
          showDetachError(
            { code: (state.job.error || {}).code || "interrupted", message: (state.job.error || {}).message || "任务中断" },
            state.job
          );
        } catch (error) {
          toast(error.message);
        }
      });
    } catch (_) { /* jobs are a diagnostic, not a boot blocker */ }
  }

  async function cleanupDetach() {
    if (!S.detach.jobId) {
      toast("没有可清理的任务。");
      return;
    }
    try {
      const confirmed = await api("dialog/confirm", {
        title: "清理剥离临时目录",
        message: "只删除失败/中断任务的临时目录，不删除源文件、不删除已发布的交接包。继续？",
      });
      if (!confirmed.confirmed) return;
      const data = await api("passport/detach-cleanup", { job_id: S.detach.jobId, remove_temp: true });
      toast(data.removed && data.removed.length ? "已清理 " + data.removed.length + " 个临时目录" : "没有可清理的临时目录");
      await pollDetachState();
    } catch (error) {
      toast(error.code + " · " + error.message);
    }
  }

  function hideModal(id) {
    const node = $(id);
    if (node) node.hidden = true;
  }

  function bindDetach() {
    document.querySelectorAll("#detach-sources button").forEach((button) => {
      button.addEventListener("click", () => setDetachSource(button.dataset.source));
    });
    $("btn-pick-claude-home").addEventListener("click", () => pickDirectory("claude_home", "detach-claude-home"));
    $("btn-pick-codex-home").addEventListener("click", () => pickDirectory("codex_home", "detach-codex-home"));
    if ($("btn-pick-cursor-home")) $("btn-pick-cursor-home").addEventListener("click", () => pickDirectory("cursor_home", "detach-cursor-home"));
    if ($("btn-pick-cursor-cli-home")) $("btn-pick-cursor-cli-home").addEventListener("click", () => pickDirectory("cursor_cli_home", "detach-cursor-cli-home"));
    if ($("btn-pick-antigravity-home")) $("btn-pick-antigravity-home").addEventListener("click", () => pickDirectory("antigravity_home", "detach-antigravity-home"));
    $("btn-refresh-claude").addEventListener("click", () => refreshDetachEnv("claude"));
    $("btn-refresh-codex").addEventListener("click", () => refreshDetachEnv("codex"));
    if ($("btn-refresh-cursor")) $("btn-refresh-cursor").addEventListener("click", () => refreshDetachEnv("cursor"));
    if ($("btn-refresh-antigravity")) $("btn-refresh-antigravity").addEventListener("click", () => refreshDetachEnv("antigravity"));
    $("codex-show-hidden").addEventListener("change", (event) => {
      S.detach.showHidden.codex = !!event.target.checked;
      renderDetachSessions("codex", S.detach.env.codex || { sessions: S.detach.sessions.codex || [] });
    });
    if ($("cursor-show-hidden")) {
      $("cursor-show-hidden").addEventListener("change", (event) => {
        S.detach.showHidden.cursor = !!event.target.checked;
        renderDetachSessions("cursor", S.detach.env.cursor || { sessions: S.detach.sessions.cursor || [] });
      });
    }
    if ($("antigravity-show-hidden")) {
      $("antigravity-show-hidden").addEventListener("change", (event) => {
        S.detach.showHidden.antigravity = !!event.target.checked;
        renderDetachSessions("antigravity", S.detach.env.antigravity || { sessions: S.detach.sessions.antigravity || [] });
      });
    }
    $("btn-pick-detach-zstd").addEventListener("click", () => pickFile("zstd", "detach-zstd"));
    $("btn-pick-detach-out").addEventListener("click", () => pickDirectory("detach_out", "detach-out"));
    $("btn-pick-detach-repo").addEventListener("click", () => pickDirectory("detach_repo", "detach-repo"));
    $("btn-pick-detach-handoff").addEventListener("click", () => pickFile("detach_bundle", "detach-handoff"));
    if ($("btn-pick-detach-trae-repo")) $("btn-pick-detach-trae-repo").addEventListener("click", () => pickDirectory("detach_repo", "detach-repo"));
    if ($("btn-pick-detach-trae-handoff")) $("btn-pick-detach-trae-handoff").addEventListener("click", () => pickFile("detach_bundle", "detach-handoff"));
    document.querySelectorAll("#detach-trae-modes button").forEach((button) => {
      button.addEventListener("click", () => setTraeMode(button.dataset.traeMode));
    });
    if ($("btn-refresh-trae")) $("btn-refresh-trae").addEventListener("click", () => refreshDetachEnv("trae"));
    if ($("btn-trae-empty-connect")) $("btn-trae-empty-connect").addEventListener("click", openTraeGuideModal);
    const scheduleTraeRefresh = () => {
      if (S.detach.source !== "trae") return;
      if (S.detach.traeTimer) clearTimeout(S.detach.traeTimer);
      S.detach.traeTimer = setTimeout(() => {
        S.detach.traeTimer = null;
        if (S.detach.source === "trae") refreshDetachEnv("trae");
      }, 350);
    };
    $("detach-repo").addEventListener("input", () => {
      $("detach-repo").dataset.userSet = "1";
      delete $("detach-repo").dataset.autoFilled;
      syncTraeMirror();
      syncCaptureGate();
      scheduleTraeRefresh();
    });
    $("detach-handoff").addEventListener("input", syncTraeMirror);
    $("detach-capture-git").addEventListener("change", () => {
      $("detach-capture-git").dataset.userSet = "1";
    });
    if ($("detach-trae-repo")) {
      $("detach-trae-repo").addEventListener("input", () => {
        if ($("detach-repo").value !== $("detach-trae-repo").value) {
          $("detach-repo").value = $("detach-trae-repo").value;
          syncCaptureGate();
        }
      });
    }
    $("btn-read-clipboard").addEventListener("click", readClipboardIntoPaste);
    $("btn-clear-paste").addEventListener("click", () => {
      $("detach-paste-text").value = "";
      updatePasteCount();
    });
    $("detach-paste-text").addEventListener("input", updatePasteCount);
    syncTraeMirror();
    syncCaptureGate();
    $("btn-detach-start").addEventListener("click", () => startDetach());
    $("btn-detach-retry").addEventListener("click", () => { if (!S.detach.running) startDetach(); });
    const closeAndRetry = (modalId, flags) => {
      hideModal(modalId);
      startDetach(Object.assign({}, S.detach.lastAttemptOpts || {}, flags));
    };
    if ($("btn-overlay-unknown-cancel")) {
      $("btn-overlay-unknown-cancel").addEventListener("click", () => {
        hideModal("overlay-unknown-modal");
        setPill($("detach-pill"), "neutral", "未开始");
        $("detach-hint").textContent = "已取消合并；请更换或移除“补充已有交接材料”后再生成。";
      });
    }
    if ($("btn-overlay-unknown-merge")) {
      $("btn-overlay-unknown-merge").addEventListener("click", () => closeAndRetry("overlay-unknown-modal", { allow_unknown_project: true }));
    }
    if ($("btn-lock-confirm-cancel")) {
      $("btn-lock-confirm-cancel").addEventListener("click", () => {
        hideModal("lock-confirm-modal");
        setPill($("detach-pill"), "neutral", "未开始");
        $("detach-hint").textContent = "已取消重新生成；请确认之前的生成任务已经停止后再试。";
      });
    }
    if ($("btn-lock-confirm-regenerate")) {
      $("btn-lock-confirm-regenerate").addEventListener("click", () => closeAndRetry("lock-confirm-modal", { force_stale: true }));
    }
    $("btn-detach-cleanup").addEventListener("click", cleanupDetach);
    $("btn-detach-open").addEventListener("click", async () => {
      try { await api("open/folder", { target: "detach" }); } catch (error) { toast(error.message); }
    });
    $("btn-detach-copy").addEventListener("click", async () => {
      const result = (S.detach.job && S.detach.job.result) || {};
      if (!result.passport) { toast("还没有可复制的交接包路径"); return; }
      try { await copyText(result.passport, "交接包路径"); } catch (_) { toast("复制失败，请手动选择路径复制"); }
    });
    $("btn-detach-continue").addEventListener("click", async () => {
      const result = (S.detach.job && S.detach.job.result) || {};
      if (S.busy) return;
      if (result.passport) await openPassport(result.passport, { fromGive: true });
      else toast("还没有可继续检查的交接包。");
    });
    $("btn-drafts-md").addEventListener("click", () => {
      const documentData = selectedDraftDocument();
      if (documentData) downloadText("drafts-selected.md", draftMarkdown(documentData), "text/markdown");
    });
    $("btn-drafts-json").addEventListener("click", () => {
      const documentData = selectedDraftDocument();
      if (documentData) downloadText("drafts-selected.json", JSON.stringify(documentData, null, 2) + "\n", "application/json");
    });
    setDetachSource("claude");
  }

  function gitSnapshotText(report) {
    if (report.snapshot_origin === "current_repo_snapshot") {
      if (report.applied === "clean_snapshot") {
        return "当前仓库快照（干净），未应用补丁";
      }
      if (report.historical_match === false) {
        return "已按确认应用；HEAD 与会话不一致";
      }
      return "快照补丁已应用（基线 current_head）";
    }
    if (report.snapshot_origin === "legacy_materials") {
      return "legacy Git 现场已恢复";
    }
    if (report.snapshot_origin === "missing") {
      return "未恢复快照，工作区为基线";
    }
    return "—";
  }

  function renderPassportEnv(env) {
    const bar = $("passport-env-bar");
    if (!env) {
      bar.hidden = true;
      $("continue-env-bar").hidden = true;
      return;
    }
    bar.hidden = false;
    const ok = env.status === "ok";
    bar.className = "env-bar" + (ok ? " ok" : "");
    setPill($("passport-env-pill"), ok ? "ok" : "bad", ok ? "通过" : "需修复");
    $("passport-env-title").textContent = ok
      ? "环境自检通过"
      : "环境自检未通过（不阻塞接上，会阻塞验收）";
    $("passport-env-missing").innerHTML = (env.missing || [])
      .map((item) => `<li>${esc(item)}</li>`)
      .join("");
    const fix = String(env.repair_command || "").trim();
    $("passport-env-fix-row").hidden = !fix;
    $("passport-env-fix").textContent = fix;
    $("passport-env-hint").textContent = ok
      ? ""
      : (fix
        ? "复制后在工作区执行；装好后重新运行验收。"
        : (env.repair_hint || "按缺失项手动修复后重新运行验收。"));
    const continueBar = $("continue-env-bar");
    continueBar.hidden = false;
    continueBar.className = "env-bar" + (ok ? " ok" : "");
    setPill($("continue-env-pill"), ok ? "ok" : "bad", ok ? "通过" : "需修复");
    $("continue-env-title").textContent = ok
      ? "环境自检通过"
      : "环境自检未通过（不阻塞接上，会阻塞验收）";
    $("continue-env-missing").innerHTML = (env.missing || [])
      .map((item) => `<li>${esc(item)}</li>`)
      .join("");
    $("continue-env-fix-row").hidden = !fix;
    $("continue-env-fix").textContent = fix;
    $("continue-env-hint").textContent = ok
      ? ""
      : (fix
        ? "复制后在工作区执行；装好后重新运行验收。"
        : (env.repair_hint || "按缺失项手动修复后重新运行验收。"));
  }

  function renderAttachDestination(report, ctx) {
    const box = $("passport-destination-box");
    if (!box) return;
    const plain = ctx.workspace && report.workspace_mode === "plain";
    const fileSnapshot = ctx.fileSnapshot || (ctx.workspace && report.workspace_mode === "file_snapshot");
    const thread = report.native_thread || {};
    const threadId = thread.thread_id || "";
    const cwd = thread.cwd || report.repo || "";
    const desktop = thread.desktop || {};
    const desktopListed = desktop.listed === true;
    const desktopName = thread.name || desktop.name || "";
    const codexCreated = ctx.codexCreated;
    let title = "";
    let detail = "";
    let hint = "";
    let openPath = "";
    let pathForCopy = "";
    let command = "";
    if (ctx.workspace) {
      const label = report.target === "trae_workspace"
        ? "TRAE"
        : report.target === "claude_workspace"
          ? "Claude"
          : report.target === "cursor_workspace"
            ? "Cursor"
            : "Antigravity";
      title = plain
        ? `${label} 旧版普通工作区（仅交接材料，不包含项目源码）`
        : fileSnapshot
          ? `${label} 项目工作区已生成（完整项目快照复制，无 Git 基线）`
          : `${label} 项目工作区已生成（Git 隔离工作树）`;
      detail = `工作区：<code>${esc(report.workspace || "")}</code><br>` +
        `材料目录：<code>${esc(ctx.materialsPath || "")}</code><br>` +
        (report.report_path ? `报告：<code>${esc(report.report_path)}</code><br>` : "");
      if (plain) {
        detail += "<b>旧版普通工作区：</b>仅保留已有交接材料目录，不包含项目源码；不再作为目标 Agent 项目登记或打开。<br>";
      } else if (fileSnapshot) {
        const snap = report.project_snapshot || {};
        detail += `<b>完整项目快照复制：</b>源项目无 Git，已按完整项目快照复制到隔离工作区（${esc(String(snap.file_count || "?"))} 个文件，${esc(String(snap.total_bytes || 0))} 字节）；没有 Git 基线。<br>`;
      }
      const entries = report.entry_files || [];
      if (entries.length) {
        detail += "入口文件：" + entries.map((item) => `<code>${esc(item.path)}</code>`).join("、") + "<br>";
      }
      const hooks = report.hooks_injection || null;
      if (hooks && hooks.status === "armed") {
        detail += `TRAE 一次性接手提示已预备（${esc(String(hooks.context_chars || 0))} 字符）。<br>`;
      } else if (hooks && hooks.status === "failed") {
        detail += `TRAE 接手提示预备失败：<code>${esc(hooks.reason || hooks.message || "unknown")}</code><br>`;
      }
      const claudeDesktop = report.claude_desktop || {};
      if (report.target === "claude_workspace" && claudeDesktop.status === "registered") {
        detail += `Claude 桌面端项目：<b>${esc(claudeDesktop.name || "")}</b>（${claudeDesktop.signed ? "已签名登记" : "未签名登记"}${claudeDesktop.created ? "，新建" : "，已有项目已刷新"}）<br>` +
          (claudeDesktop.spaces_file ? `登记文件：<code>${esc(claudeDesktop.spaces_file)}</code><br>` : "");
      } else if (report.target === "claude_workspace" && claudeDesktop.status === "legacy_preserved") {
        detail += "Claude 桌面端项目：旧版登记保留（未重新登记，不包含项目源码的旧工作区不再作为 Claude 项目写入）<br>";
      } else if (report.target === "claude_workspace" && claudeDesktop.status === "blocked_not_project") {
        detail += "Claude 桌面端项目登记：已阻止（目录不包含项目源码，纯交接材料目录禁止登记为 Claude 项目）<br>";
      } else if (report.target === "claude_workspace" && claudeDesktop.status && claudeDesktop.status !== "not_requested") {
        detail += `Claude 桌面端项目登记：未完成（<code>${esc(claudeDesktop.code || claudeDesktop.reason || claudeDesktop.status)}</code>）<br>`;
      }
      openPath = report.workspace || "";
      pathForCopy = openPath;
      const traeOpen = report.open || {};
      if (report.target === "trae_workspace" && traeOpen.requested) {
        detail += traeOpen.opened
          ? `TRAE 工作区：<b>已请求 TRAE 打开</b>（${esc(traeOpen.mode || "trae_gui")}）<br>`
          : `TRAE 工作区打开失败：<code>${esc(traeOpen.error || traeOpen.reason || "unknown")}</code><br>`;
      } else if ((report.target === "cursor_workspace" || report.target === "antigravity_workspace") && traeOpen.requested) {
        const toolName = report.target === "cursor_workspace" ? "Cursor" : "Antigravity";
        detail += traeOpen.opened
          ? `${toolName} 工作区：<b>已请求打开工作区文件夹</b>（${esc(traeOpen.mode || "gui")}；未创建原生聊天会话）<br>`
          : `${toolName} 工作区打开失败：<code>${esc(traeOpen.error || traeOpen.reason || "unknown")}</code><br>`;
      }
      if (report.target === "trae_workspace") {
        hint = plain
          ? "这是旧版普通工作区，仅保留资料，不再作为 TRAE 项目打开；请重新选择真实项目目录完成接手。"
          : (traeOpen.opened
            ? "已自动用 TRAE 打开该工作区窗口；若 TRAE 已在运行，可能会新建一个窗口。请在该窗口新建会话；若已开启自动采集，请先信任项目自动采集。"
            : "下一步：点击“在 TRAE 中打开工作区”（或手动在 TRAE 中打开该文件夹），再新建会话；若已开启自动采集，请先信任项目自动采集。");
      } else if (report.target === "claude_workspace") {
        hint = plain
          ? "这是旧版普通工作区及既有 Claude 项目登记，仅保留资料，不会重新登记为 Claude 项目；请重新选择真实项目目录完成接手。"
          : (claudeDesktop.status === "registered"
            ? (claudeDesktop.desktop_app_running
              ? `已登记到 Claude 桌面端项目列表「${claudeDesktop.name || ""}」，但检测到 Claude 桌面端正在运行：请完全退出 Claude 桌面端（含托盘）后重新打开查看；若仍未出现，请先退出 Claude 桌面端，再点“用精简上下文重新接手”重新登记后打开 Claude。`
              : `已登记到 Claude 桌面端项目列表「${claudeDesktop.name || ""}」：请打开 Claude 桌面端，在项目/空间列表中打开该工作区并新建会话；CLAUDE.md 会引导读取 @AGENTTRANSFER_HANDOFF.md。`)
            : "下一步：在 Claude Desktop 中打开该工作区并新建会话；若项目列表中没有出现，请完全退出并重启 Claude 桌面端，或手动打开该工作区文件夹。CLAUDE.md 会引导读取 @AGENTTRANSFER_HANDOFF.md。");
      } else if (report.target === "cursor_workspace" || report.target === "antigravity_workspace") {
        const toolName = report.target === "cursor_workspace" ? "Cursor" : "Antigravity";
        hint = plain
          ? "这是旧版普通工作区，仅保留资料；请重新选择真实项目目录完成接手。"
          : (traeOpen.opened
            ? `已自动用 ${toolName} 打开该工作区文件夹；请在 ${toolName} 中新建对话继续开发（不会恢复或创建原生聊天会话）。`
            : `下一步：点击“在 ${toolName} 中打开工作区”（或手动在 ${toolName} 中打开该文件夹），再新建对话继续开发；不会恢复或创建原生聊天会话。`);
      }
      if (fileSnapshot) hint += " 注意：源项目没有 Git 基线，工作区由完整项目快照复制生成，未恢复 Git 现场。";
    } else if (ctx.codex) {
      title = codexCreated
        ? (plain ? "Codex 新线程已创建（普通工作区，未恢复 Git 项目）" : "Codex 新线程已创建")
        : "Codex 新线程未完成";
      if (codexCreated) {
        const injection = report.injection || {};
        detail = `已新建 Codex 线程：<code>${esc(threadId)}</code><br>` +
          (desktopName
            ? `桌面端显示名：<b>${esc(desktopName)}</b>${desktopListed ? "（已确认在线程列表中可见）" : ""}<br>`
            : "") +
          `工作目录：<code>${esc(cwd)}</code><br>` +
          (report.report_path ? `报告：<code>${esc(report.report_path)}</code><br>` : "") +
          (ctx.materialsPath ? `材料目录：<code>${esc(ctx.materialsPath)}</code><br>` : "") +
          (plain ? "<b>未恢复代码现场：</b>工作区是普通目录，没有创建独立工作区，也没有应用代码修改。<br>" : "") +
          (injection.executed
            ? `历史注入：已注入 ${esc(String(injection.injected || 0))}/${esc(String(injection.item_count || 0))} 项（${esc(injection.method || "thread/inject_items")}）。`
            : "历史注入：未执行。");
        command = `codex resume ${threadId}`;
      } else {
        detail = "未创建新的 Codex 线程；请查看下方警告或错误信息。";
      }
      openPath = cwd;
      pathForCopy = cwd;
      hint = codexCreated
        ? (desktopListed && desktopName
          ? `下一步：打开 Codex 桌面端，在线程列表中找到「${desktopName}」。历史已注入模型上下文，但不会显示为旧聊天记录；首次发送消息时模型会读取这些历史。`
          : "未能确认线程已写入 Codex 桌面端列表；请点击“在 Codex 桌面端打开”，或使用复制打开命令。")
        : "";
    } else {
      title = "上下文材料已生成";
      detail = `输出目录：<code>${esc(report.output || "")}</code><br>` +
        `文件：${esc((report.files || []).join("、") || "—")}`;
      openPath = report.output || "";
      pathForCopy = openPath;
      hint = "可把这些上下文文件交给任意 Agent 读取。";
    }
    box.hidden = false;
    box.className = "destination-box" + ((plain || (ctx.codex && !codexCreated)) ? " warn" : "");
    $("passport-destination-title").textContent = title;
    $("passport-destination-detail").innerHTML = detail;
    $("passport-destination-hint").textContent = hint;
    $("btn-open-attach-folder").hidden = !openPath;
    $("btn-open-attach-folder").textContent = ctx.codex ? "打开工作目录" : ctx.workspace ? "打开工作区文件夹" : "打开输出目录";
    $("btn-copy-attach-path").hidden = !pathForCopy;
    $("btn-copy-codex-id").hidden = !(ctx.codex && threadId);
    $("btn-copy-codex-cmd").hidden = !(ctx.codex && command);
    const openCodexThread = $("btn-open-codex-thread");
    if (openCodexThread) openCodexThread.hidden = !(ctx.codex && threadId);
    const openTraeWorkspace = $("btn-open-trae-workspace");
    if (openTraeWorkspace) {
      openTraeWorkspace.hidden = !(ctx.workspace && report.target === "trae_workspace" && !plain && openPath);
      openTraeWorkspace.classList.add("primary");
      openTraeWorkspace.classList.remove("ghost");
    }
    const openCursorWorkspace = $("btn-open-cursor-workspace");
    if (openCursorWorkspace) {
      openCursorWorkspace.hidden = !(ctx.workspace && report.target === "cursor_workspace" && !plain && openPath);
      openCursorWorkspace.classList.add("primary");
      openCursorWorkspace.classList.remove("ghost");
    }
    const openAntigravityWorkspace = $("btn-open-antigravity-workspace");
    if (openAntigravityWorkspace) {
      openAntigravityWorkspace.hidden = !(ctx.workspace && report.target === "antigravity_workspace" && !plain && openPath);
      openAntigravityWorkspace.classList.add("primary");
      openAntigravityWorkspace.classList.remove("ghost");
    }
    const folderButton = $("btn-open-attach-folder");
    if (folderButton) {
      const nativeIsPrimary = [openTraeWorkspace, openCursorWorkspace, openAntigravityWorkspace]
        .some((button) => button && !button.hidden);
      folderButton.classList.toggle("primary", !nativeIsPrimary);
      folderButton.classList.toggle("ghost", nativeIsPrimary);
    }
    S.attachDestination = {
      target: report.target || "",
      path: openPath,
      pathLabel: pathForCopy,
      threadId: threadId,
      codexCommand: command,
    };
  }

  function renderPassportAttach(report) {
    const workspace = report.target === "trae_workspace" || report.target === "claude_workspace" || report.target === "cursor_workspace" || report.target === "antigravity_workspace";
    const codex = report.target === "codex_thread";
    const targetName = { trae_workspace: "TRAE", claude_workspace: "Claude", cursor_workspace: "Cursor", antigravity_workspace: "Antigravity" }[report.target] || "项目";
    const materialsPath = report.materials_dir || (typeof report.materials === "string" ? report.materials : "");
    const plain = workspace && report.workspace_mode === "plain";
    const fileSnapshot = workspace && report.workspace_mode === "file_snapshot";
    const workspaceTitle = plain
      ? "旧版普通工作区（仅交接材料，不包含项目源码）"
      : fileSnapshot
        ? `${targetName} 项目工作区已生成（完整项目快照复制）`
        : workspace
          ? `${targetName} 项目工作区已生成（Git 隔离工作树）`
          : "上下文材料已生成";
    const codexCreated = !!(report.native_session_created || (report.native_thread || {}).created);
    const pillText = codex
      ? (codexCreated ? "Codex 新线程已创建" : "Codex 新线程未完成")
      : workspaceTitle;
    setPill($("passport-result-pill"), (codex && !codexCreated) || plain ? "warn" : "ok", pillText);
    setPill(
      $("passport-attach-pill"),
      (codex && !codexCreated) || plain ? "warn" : "ok",
      codex ? (codexCreated ? "新线程已创建" : "新线程未完成") : (plain ? "旧版普通工作区（保留）" : "已生成 · " + report.target),
    );
    renderAttachDestination(report, { workspace, codex, codexCreated, materialsPath, fileSnapshot, target: report.target || "" });
    const env = report.env || null;
    renderPassportEnv(env);
    if (Array.isArray(report.missing_layers)) renderMissingLayers(report.missing_layers);
    else clearMissingPanel();
    const nativeText = codex
      ? (codexCreated
        ? `是（新建 Codex 线程 ${((report.native_thread || {}).thread_id) || report.native_session || ""}）`
        : "否")
      : (report.native_session
        ? "是"
        : `false（${workspace ? "工作区模式，不创建聊天会话" : "仅写材料"}）`);
    const rows = [
      ["agent_id", report.agent_id],
      ["target", report.target],
      ["workspace_mode", workspace ? (plain ? "plain（旧版普通工作区，仅交接材料）" : fileSnapshot ? "file_snapshot（完整项目快照复制，无 Git 基线）" : "git_worktree（独立工作区）") : (report.workspace_mode === "direct" ? "direct（真实项目目录）" : "—")],
      ["git_restored", workspace || codex ? String(report.git_restored === true) : "—"],
      ["native_session_created", nativeText],
      ["session_injection", report.session_injection || "none"],
      ["workspace_only", String(report.workspace_only)],
      ["same_model", String(report.same_model)],
      ["identity_continuity", report.identity_continuity],
      ["attach_id", report.attach_id],
      ["attached_at", report.attached_at],
      ["报告", report.report_path],
    ];
    if (env) {
      rows.push([
        "环境自检",
        env.status === "ok"
          ? "通过"
          : `缺少 ${(env.missing || []).length} 项（会阻塞验收）`,
      ]);
    }
    const mcp = (report.host_integrations || {}).trae_mcp;
    const claudeIntegration = report.claude_integration || null;
    const cursorIntegration = report.cursor_integration || null;
    const antigravityIntegration = report.antigravity_integration || null;
    if (workspace) {
      rows.push([plain ? "旧版普通工作区" : fileSnapshot ? "完整项目快照隔离工作区" : "Git 隔离工作区", report.workspace]);
      rows.push(["材料目录", materialsPath]);
      if (mcp) {
        const mcpStatus = mcp.status === "configured"
          ? "已写入"
          : mcp.status === "unchanged"
            ? "已存在"
            : mcp.status === "error"
              ? `失败：${mcp.code || mcp.message || "unknown"}`
              : mcp.status;
        const mcpSuffix = mcp.status === "configured" ? "（重载 TRAE 窗口后生效）" : "";
        const check = mcp.check;
        const checkText = check
          ? check.status === "ok"
            ? " · 自检通过"
            : check.status === "unavailable"
              ? " · 自检不可用"
              : check.status === "not_run"
                ? " · 未运行自检"
                : " · 自检失败"
          : "";
        rows.push(["TRAE MCP", `${mcpStatus} · ${mcp.mcp_config || ""}${mcpSuffix}${checkText}`]);
      }
      if (claudeIntegration) {
        rows.push([
          "Claude MCP",
          `${claudeIntegration.written ? "已写入" : (claudeIntegration.reason || "无需写入")} · ${claudeIntegration.config_path || ""}`,
        ]);
        if (claudeIntegration.backup) rows.push(["Claude MCP 备份", claudeIntegration.backup]);
      }
      if (cursorIntegration) {
        rows.push([
          "Cursor MCP",
          `${cursorIntegration.written ? "已写入" : (cursorIntegration.reason || cursorIntegration.status || "无需写入")} · ${cursorIntegration.config_path || ""}`,
        ]);
        if (cursorIntegration.backup) rows.push(["Cursor MCP 备份", cursorIntegration.backup]);
        if (cursorIntegration.sidecar) rows.push(["Cursor MCP 记录", cursorIntegration.sidecar]);
      }
      if (antigravityIntegration) {
        rows.push([
          "Antigravity 工作区 MCP",
          `${antigravityIntegration.written ? "已写入" : (antigravityIntegration.reason || antigravityIntegration.status || "无需写入")} · ${antigravityIntegration.config_path || ""}`,
        ]);
        if (antigravityIntegration.backup) rows.push(["Antigravity MCP 备份", antigravityIntegration.backup]);
        if (antigravityIntegration.sidecar) rows.push(["Antigravity MCP 记录", antigravityIntegration.sidecar]);
      }
      const claudeDesktop = report.target === "claude_workspace" ? (report.claude_desktop || null) : null;
      if (claudeDesktop) {
        const status = claudeDesktop.status;
        const statusText = status === "registered"
          ? `已写入项目列表「${claudeDesktop.name || ""}」（${claudeDesktop.signed ? "已签名" : "未签名"}${claudeDesktop.created ? "，新建" : "，已有"}）`
          : status === "not_available"
            ? `未检测到 Claude 桌面端（${claudeDesktop.reason || "not_found"}）`
            : status === "legacy_preserved"
              ? "旧版登记保留（未重新登记）"
              : status === "blocked_not_project"
                ? "已阻止：目录不包含项目源码，禁止登记为 Claude 项目"
                : status === "error"
                  ? `登记失败：${claudeDesktop.code || "error"} · ${claudeDesktop.message || ""}`
                  : "未请求登记";
        rows.push(["Claude 桌面端项目登记", statusText]);
        if (claudeDesktop.spaces_file) rows.push(["Claude 桌面端空间文件", claudeDesktop.spaces_file]);
        if (claudeDesktop.backup) rows.push(["Claude 空间文件备份", claudeDesktop.backup]);
        if (status === "registered") {
          rows.push([
            "Claude 桌面端可见性",
            claudeDesktop.desktop_app_running
              ? "已写入本地项目列表文件；检测到 Claude 桌面端正在运行，请完全退出后重新打开（若仍未显示，请退出 Claude 后重新接手登记）"
              : "已写入本地项目列表文件，尚未实测桌面界面；请打开或重启 Claude 桌面端查看",
          ]);
        }
      }
      const hooks = report.hooks_injection || null;
      if (hooks) {
        const hooksText = hooks.status === "armed"
          ? `已预备一次性注入 · ${hooks.event_type || "SessionStart"} · ${hooks.context_chars || 0} chars · ${hooks.hooks_db || ""}`
          : hooks.status === "not_requested"
            ? "未请求"
            : `失败：${hooks.reason || hooks.message || "unknown"}`;
        rows.push(["TRAE 接手提示", hooksText]);
        if (hooks.status === "armed") {
          rows.push(["自动采集配置", hooks.hook_config_path || ""]);
          if (hooks.note) rows.push(["自动采集说明", hooks.note]);
        }
      }
      if (report.open && (report.target === "trae_workspace" || report.target === "cursor_workspace" || report.target === "antigravity_workspace")) {
        rows.push(["打开工作区", report.open.requested
          ? (report.open.opened
            ? `已请求并打开（${report.open.mode}）${report.native_session ? "" : "；仅打开工作区，不恢复原生会话"}`
            : `已请求，未打开（${report.open.error || report.open.reason || "unknown"}）`)
          : "未请求"]);
      }
      if (plain) {
        rows.push(["Git 现场", "旧版普通工作区：仅交接材料，不包含项目源码，不恢复 Git 现场"]);
      } else if (fileSnapshot) {
        const snap = report.project_snapshot || {};
        rows.push(["项目现场", `完整项目快照复制（源项目无 Git；${snap.file_count || "?"} 个文件，${snap.total_bytes || 0} 字节；无 Git 基线）`]);
      } else if (report.snapshot_origin) {
        rows.push(["runtime Git", gitSnapshotText(report)]);
        rows.push(["快照来源", report.snapshot_origin]);
        rows.push(["应用结果", report.applied || "—"]);
        rows.push(["应用基线", report.applied_base || "—"]);
        rows.push(["脏层", (report.dirty_layers || []).join("、") || "无"]);
      }
      if ((report.entry_files || []).length) {
        rows.push(["Agent 入口文件", report.entry_files.map((item) => item.path).join("\n")]);
      }
    } else if (codex) {
      const thread = report.native_thread || {};
      const injection = report.injection || {};
      const desktop = thread.desktop || {};
      rows.push(["目标仓库 / 目录", report.repo || ""]);
      rows.push(["新线程 thread_id", thread.thread_id || "未创建"]);
      rows.push(["新线程 cwd", thread.cwd || report.repo || ""]);
      if (thread.name) rows.push(["桌面端显示名", thread.name]);
      if (desktop.applied || desktop.listed !== undefined) {
        rows.push([
          "桌面端可见性",
          desktop.listed === true
            ? "已在线程列表确认可见"
            : desktop.preview_set
              ? "已写入预览，列表未确认"
              : "未写入桌面端预览",
        ]);
      }
      rows.push(["历史注入", injection.executed
        ? `${injection.method || "thread/inject_items"} · 已注入 ${injection.injected || 0}/${injection.item_count || 0} 项 · 回读 ${injection.readback || "unavailable"}`
        : "未执行"]);
      if (injection.plan_sha256) rows.push(["注入计划 SHA-256", injection.plan_sha256]);
      if (report.original_session_id) rows.push(["原会话（不恢复）", report.original_session_id]);
      if (report.workspace) rows.push(["普通工作区", report.workspace]);
      if (materialsPath) rows.push(["材料目录", materialsPath]);
      if ((report.entry_files || []).length) {
        rows.push(["Agent 入口文件", report.entry_files.map((item) => item.path).join("\n")]);
      }
    } else {
      rows.push(["输出目录", report.output]);
      rows.push(["文件", (report.files || []).join("、")]);
    }
    const plan = report.context_plan || {};
    const budgetInfo = report.budget || {};
    if (plan.plan_id) {
      rows.push([
        "新会话初始内容计划",
        `${plan.plan_id} · 模式 ${plan.mode_requested || ""}/${plan.mode_used || ""} · ${plan.selection_reason || ""}\n` +
        `估算载荷 ${budgetInfo.estimated_payload_tokens ?? plan.estimated_payload_tokens ?? "?"} × ${plan.safety_factor || 1.25} = ${budgetInfo.budgeted_tokens ?? plan.budgeted_tokens ?? "?"} / 预算 ${budgetInfo.budget_tokens ?? plan.budget_tokens ?? "?"} tokens（本地字符估算）\n` +
        `选中消息 ${((plan.counts || {}).selected_messages ?? 0)} · 选中片段 ${((plan.counts || {}).selected_slices ?? 0)} · 归档未加载 ${((plan.counts || {}).archived_records ?? 0)} · 工具记录 ${((plan.counts || {}).tool_records ?? 0)}`,
      ]);
      rows.push(["计划 SHA-256", plan.plan_sha256 || ""]);
      const retrieval = plan.retrieval || {};
      rows.push(["历史检索入口", `${retrieval.history_index || ""} · 工具：${(retrieval.mcp_tools || []).join(", ")}`]);
      rows.push(["入口通道", (plan.entry_channels || []).join(", ")]);
    }
    const availability = report.availability || {};
    if (availability.first_reply) {
      rows.push([
        "实际状态（未实测不冒充通过）",
        `工作区已准备=${availability.workspace_prepared} · 入口存在=${availability.entry_exists} · 实际读到内容=${availability.content_loaded} · 历史工具可调用=${availability.history_tools_callable} · 首条新消息=${availability.first_reply} · 连续续聊=${availability.multi_turn_chat} · 开发任务=${availability.development_task}`,
      ]);
    }
    const warnings = report.warnings || [];
    const criticalWarnings = warnings.filter((item) => {
      const text = String(item || "");
      return /^(env_missing|git_restore_failed|runtime_git_missing|messages_missing|messages_partial|message_truncated|context_missing|hooks_failed|mcp_error|open_failed|native_session_failed|claude.*failed|trae.*failed|cursor.*failed|antigravity.*failed)/i.test(text);
    });
    const normalWarnings = warnings.filter((item) => !criticalWarnings.includes(item));
    if (normalWarnings.length) {
      rows.push([
        "已完成 / 处理说明",
        `已按当前设置完成 ${normalWarnings.length} 项正常处理（工作区模式、预算筛选、工具记录归档或版本确认等）；原始条目见下方“处理说明与完整警告”。`,
      ]);
    }
    keysGrid($("passport-result-facts"), rows);
    const criticalFriendly = criticalWarnings.map((item) => {
      const map = {
        env_missing: "环境自检发现缺失项，可能影响后续运行或验收。",
        runtime_git_missing: "没有可用的 Git 快照，代码修改未完整恢复。",
        git_restore_failed: "代码现场恢复失败，请查看详情后手动处理。",
        messages_partial: "部分对话消息未带入新会话，可在历史原文中搜索。",
        hooks_failed: "一次性接手提示未预备成功，可稍后手动发送交接说明。",
      };
      return map[item] || item;
    });
    $("passport-result-warnings").hidden = false;
    $("passport-result-warnings").innerHTML =
      "<b>需要关注：</b>" +
      (criticalFriendly.length
        ? `<ul class="tight">${criticalFriendly.map((item) => `<li>${esc(item)}</li>`).join("")}</ul>`
        : '<div class="hint">没有会影响继续工作的阻塞项。</div>') +
      `<details class="fold-card" style="margin-top:6px"><summary>处理说明与完整警告（${warnings.length} 项）</summary>` +
      (warnings.length
        ? `<ul class="tight">${warnings.map((item) => `<li><code>${esc(item)}</code></li>`).join("")}</ul>`
        : '<div class="hint">无</div>') +
      "</details>";
    let paths;
    if (workspace) {
      paths = ["工作区：" + report.workspace, "材料：" + materialsPath];
      (report.entry_files || []).forEach((item) => paths.push("入口：" + item.path));
    } else if (codex) {
      paths = ["目标仓库 / 目录：" + (report.repo || ""), "报告：" + (report.report_path || "")];
      if ((report.native_thread || {}).thread_id) paths.push("新线程：" + report.native_thread.thread_id);
      if (report.workspace) paths.push("普通工作区：" + report.workspace);
      if (materialsPath) paths.push("材料目录：" + materialsPath);
      (report.entry_files || []).forEach((item) => paths.push("入口：" + item.path));
    } else {
      paths = ["输出：" + report.output].concat((report.files || []).map((name) => "文件：" + joinPath(report.output, name)));
    }
    $("passport-result-paths").hidden = false;
    $("passport-result-paths").textContent = paths.join("\n");
    const hasManagedMcp = !!(mcp || (report.target === "cursor_workspace" && cursorIntegration) || (report.target === "antigravity_workspace" && antigravityIntegration));
    $("passport-mcp-actions").hidden = !(workspace && hasManagedMcp);
    $("passport-mcp-hint").textContent = "";
    if (workspace) {
      S.workspace = report.workspace;
      $("btn-run-workspace").disabled = false;
      $("workspace-check-hint").textContent = plain
        ? "旧版普通工作区仅含交接材料，不再用于项目运行验收。"
        : fileSnapshot
          ? "将使用完整项目快照复制生成的隔离工作区运行（无 Git 基线）。"
          : "将使用 attach 的 Git 隔离工作区运行。";
      $("first-commit-hint").textContent = plain || fileSnapshot
        ? "无 Git 基线，不做首次提交验收。"
        : "填入 40 位 SHA 后可运行。";
      $("btn-run-first").disabled = plain || fileSnapshot || !isSha($("commit-input").value.trim());
    }
    $("continue-empty").hidden = true;
    $("passport-result-card").hidden = false;
    const reconnectBtn = $("btn-passport-reconnect");
    if (reconnectBtn) reconnectBtn.hidden = false;
    const historyTools = $("passport-history-tools");
    if (historyTools) historyTools.hidden = false;
    S.passportFlowStep = "result";
    updatePassportFlowView();
    updatePassportResultHero(report);
    updateStatus();
  }

  function splitContextIds(value) {
    return String(value || "").split(/[,\n，]+/).map((item) => item.trim()).filter(Boolean);
  }

  function currentStartupBudget() {
    const preset = ($("passport-budget-preset") || {}).value || "8000";
    if (preset === "custom") {
      const custom = Number(($("passport-context-budget") || {}).value);
      return Number.isInteger(custom) && custom > 0 ? custom : 8000;
    }
    return Number(preset) || 8000;
  }

  function contextPlanOptions() {
    const mode = ($("passport-context-mode") || {}).value || "basic";
    const options = { mode, budget_tokens: currentStartupBudget() };
    const pinned = splitContextIds(($("passport-pinned-ids") || {}).value);
    const excluded = splitContextIds(($("passport-excluded-ids") || {}).value);
    if (pinned.length) options.pinned_ids = pinned;
    if (excluded.length) options.excluded_ids = excluded;
    if (mode === "smart") {
      const baseUrl = (($("passport-model-base-url") || {}).value || "").trim();
      const model = (($("passport-model-name") || {}).value || "").trim();
      const key = (($("passport-model-key") || {}).value || "").trim();
      if (baseUrl && model) {
        options.model_config = { base_url: baseUrl, model };
        if (key) options.model_config.api_key = key;
      }
      const consent = $("passport-smart-consent");
      if (consent && consent.checked && S.passportContextDisclosure && S.passportContextDisclosure.scope_sha256) {
        options.allow_external = true;
        options.external_consent_scope = S.passportContextDisclosure.scope_sha256;
      }
    }
    return options;
  }

  function contextPreviewBody() {
    const target = ($("passport-target") || {}).value || "trae_workspace";
    const body = { target };
    const repo = (($("passport-repo") || {}).value || "").trim();
    const out = (($("passport-out") || {}).value || "").trim();
    const root = (($("passport-root") || {}).value || "").trim();
    if (repo) body.repo = repo;
    if (out) body.out = out;
    if (root) body.workspace_root = root;
    return body;
  }

  function renderContextPlanPreview(data) {
    const box = $("passport-context-preview-result");
    if (!box) return;
    const plan = data.context_plan || {};
    const counts = plan.counts || {};
    const channels = plan.channels || {};
    const selected = plan.selected || [];
    const warnings = plan.warnings || [];
    const fallback = (plan.model_use || {}).fallback_reason;
    const disclosure = data.model_disclosure || (plan.model_use || {}).disclosure;
    S.passportContextDisclosure = disclosure || null;
    const consentLine = $("passport-smart-consent-line");
    if (consentLine) consentLine.hidden = !(plan.mode_requested === "smart" && disclosure);
    const channelText = Object.entries(channels).map(([key, value]) => `${key}=${value}`).join(" · ");
    const roleLabel = { user: "用户", assistant: "助手", tool: "工具", system: "系统" };
    const selectedHtml = selected.length
      ? selected.slice(0, 40).map((item) => `<li><b>${esc(roleLabel[item.role] || item.role || "消息")}</b>：${esc(item.excerpt_preview || item.excerpt || "")}<details class="fold-card" style="margin-top:4px"><summary>详情</summary><div class="hint">消息编号 <code>${esc(item.id)}</code>${item.category ? ` · 技术类型 ${esc(item.category)}` : ""}${item.reason ? ` · 原因 ${esc(item.reason)}` : ""}${item.slice ? ` · 片段 ${esc(String(item.slice.start))}-${esc(String(item.slice.end))}` : ""}${item.model_category ? ` · 模型标注 ${esc(item.model_category)}/${esc(item.model_status || "")}` : ""}${item.within_budget_after_rules !== undefined ? ` · within_budget_after_rules=${esc(String(item.within_budget_after_rules))}` : ""}</div></details></li>`).join("") + (selected.length > 40 ? `<li>…另有 ${selected.length - 40} 条，见下方技术详情</li>` : "")
      : '<li>本次没有内联历史正文（仅材料借用模式）。</li>';
    const disclosureHtml = disclosure
      ? `<div class="hint"><b>本次授权发送范围：</b>接收方 ${esc(disclosure.recipient_host)} · 模型 ${esc(disclosure.model)} · 候选 ${esc(String(disclosure.candidate_count))} 条 · 预计输入 ${esc(String(disclosure.input_tokens_estimate))} tokens（估算）；只发送候选原文供模型挑选，不会发送其他内容。原始字段见下方技术详情。</div>`
      : "";
    const modeLabel = { basic: "本地自动筛选", smart: "AI 辅助筛选" };
    const technicalHtml =
      `<details class="fold-card" style="margin-top:8px"><summary>技术详情</summary>` +
      `<div>计划 <code>${esc(plan.plan_id || "")}</code> · 指纹 <code>${esc(plan.plan_sha256 || "")}</code> · 目标 <code>${esc(plan.target || "")}</code> · 模式请求/实际 <code>${esc(plan.mode_requested || "")}/${esc(plan.mode_used || "")}</code> · 原因 <code>${esc(plan.selection_reason || "")}</code>${fallback ? ` · 回退 <code>${esc(fallback)}</code>` : ""}</div>` +
      `<div>估算载荷 ${esc(String(plan.estimated_payload_tokens ?? "?"))} tokens × ${esc(String(plan.safety_factor ?? 1.25))} = 占用 ${esc(String(plan.budgeted_tokens ?? "?"))} ≤ 上限 ${esc(String(plan.budget_tokens ?? "?"))} tokens</div>` +
      `<div>通道计量：${esc(channelText)}</div>` +
      `<div>来源记录 ${esc(String(counts.source_records ?? 0))} · 可读消息 ${esc(String(counts.readable_messages ?? 0))} · 候选消息 ${esc(String(counts.candidate_messages ?? 0))} · 选中消息 ${esc(String(counts.selected_messages ?? 0))} · 选中片段 ${esc(String(counts.selected_slices ?? 0))} · 归档未加载 ${esc(String(counts.archived_records ?? 0))} · 工具记录 ${esc(String(counts.tool_records ?? 0))}</div>` +
      `<div>入口通道：${esc((plan.entry_channels || []).join(", "))} · 历史索引：<code>${esc((plan.retrieval || {}).history_index || "")}</code></div>` +
      (disclosure ? `<div>外发披露：范围指纹 <code>${esc(disclosure.scope_sha256 || "")}</code> · ${esc(disclosure.redaction_scope || "")}</div>` : "") +
      (warnings.length ? `<div><b>警告：</b>${warnings.map((item) => `<code>${esc(item)}</code>`).join(" ")}</div>` : "") +
      `</details>`;
    const selectedCount = Number(counts.selected_messages ?? selected.length ?? 0);
    const toolRecords = Number(counts.tool_records ?? 0);
    const archivedCount = Number(counts.archived_records ?? 0);
    const leadText = `将带入 ${selectedCount} 条对话` + (toolRecords > 0 ? `，另有 ${toolRecords} 条工具记录可在历史中检索` : "") + "。";
    box.hidden = false;
    box.innerHTML =
      `<div><b>预览完成（只读，未写文件或创建会话）</b></div>` +
      `<div>${esc(leadText)}</div>` +
      disclosureHtml +
      `<div style="margin-top:6px"><b>将带入新对话的原文（按时间顺序）：</b><ul class="tight">${selectedHtml}</ul></div>` +
      `<div class="hint">按「${esc(modeLabel[plan.mode_used] || modeLabel[plan.mode_requested] || plan.mode_used || plan.mode_requested || "本地自动筛选")}」筛选；其余 ${esc(String(archivedCount))} 条已归档，可在需要时检索。</div>` +
      technicalHtml;
  }

  async function previewPassportContext() {
    const box = $("passport-context-preview-result");
    const button = $("btn-passport-context-preview");
    if (button) button.disabled = true;
    const body = contextPreviewBody();
    body.context_options = contextPlanOptions();
    try {
      const data = await api("passport/context-preview", body);
      S.passportContextPreview = data;
      const keyOptions = { ...body.context_options };
      delete keyOptions.plan_sha256;
      S.passportContextPreviewKey = JSON.stringify({ ...body, context_options: keyOptions });
      renderContextPlanPreview(data);
    } catch (error) {
      S.passportContextPreview = null;
      S.passportContextPreviewKey = "";
      if (box) {
        box.hidden = false;
        box.innerHTML = friendlyErrorHtml(error);
      }
    } finally {
      if (button) button.disabled = false;
    }
  }

  async function analyzePassportContext() {
    const box = $("passport-context-preview-result");
    try {
      const data = await api("passport/context-analyze", {});
      const a = data.analysis || {};
      if (box) {
        const readable = Number(a.readable_messages ?? 0);
        const tools = Number(a.tool_records ?? 0);
        const advice = readable === 0
          ? "这份包里几乎没有可读对话，主要是记录或工具日志，建议只把它当材料参考。"
          : (tools > readable * 2
            ? "这份包以工具记录为主、可读对话较少，建议先预览预算再接手，避免把大量工具日志带进新对话。"
            : "这份包的可读对话较充足，可以按默认预算直接预览或接手。");
        box.hidden = false;
        box.innerHTML =
          `<div><b>历史记录统计（只读，不改变任何设置）：</b>共 ${esc(String(a.records ?? 0))} 条记录，其中可读消息 ${esc(String(readable))} 条、工具记录 ${esc(String(tools))} 条、空记录 ${esc(String(a.empty_records ?? 0))} 条、疑似重复 ${esc(String(a.duplicate_candidates ?? 0))} 条。</div>` +
          `<div class="hint">${esc(advice)}</div>` +
          `<details class="fold-card" style="margin-top:6px"><summary>技术详情</summary>` +
          `<div>角色分布 ${esc(JSON.stringify(a.role_counts || {}))} · 缺失层 ${esc((a.source_missing || []).join(", ") || "无")} · 计量方法 ${esc(a.token_method || "")}（本地估算）</div>` +
          `</details>`;
      }
    } catch (error) {
      if (box) { box.hidden = false; box.innerHTML = friendlyErrorHtml(error); }
    }
  }

  async function searchPassportHistory() {
    const query = (($("passport-history-query") || {}).value || "").trim();
    const box = $("passport-history-results");
    if (!query) {
      if (box) box.textContent = "请输入关键词、文件名或用户原话。";
      return;
    }
    try {
      const data = await api("passport/context-history", { query, limit: 5, context_rounds: 1 });
      const hits = data.matches || [];
      if (!box) return;
      if (!hits.length) {
        box.innerHTML = `<b>未找到匹配。</b>可区分：来源未采集、当前入口不可访问、查询无匹配。索引范围：<code>${esc(data.passport || "")}</code>`;
        return;
      }
      const roleLabel = { user: "用户", assistant: "助手", tool: "工具", system: "系统", developer: "系统" };
      const rows = hits.map((hit) => {
        const ref = `${hit.id} · ${hit.role} · ${hit.created_at || "unknown"} · sha256:${(hit.content_sha256 || "").slice(0, 16)}`;
        const range = Array.isArray(hit.content_range) ? hit.content_range.join("-") : "";
        return `<article class="history-hit">` +
          `<div class="history-hit-head">` +
          `<span class="pill info">${esc(roleLabel[hit.role] || hit.role || "记录")}</span>` +
          `<span class="hint">${esc(hit.created_at || "时间未知")}</span>` +
          `<button class="link-btn" type="button" data-copy-ref="${esc(ref)}">复制引用</button>` +
          `</div>` +
          `<div class="history-hit-excerpt">${esc(hit.excerpt || "")}</div>` +
          (hit.truncated ? `<div class="hint">已截断</div>` : "") +
          `<details class="fold-card" style="margin-top:4px"><summary>技术详情</summary><div class="hint">消息编号 <code>${esc(hit.id)}</code> · 哈希 sha256:${esc((hit.content_sha256 || "").slice(0, 16))} · 范围 ${esc(range || JSON.stringify(hit.content_range || []))}</div></details>` +
          `</article>`;
      }).join("");
      const meta = $("passport-history-meta");
      if (meta) {
        meta.textContent = `共 ${data.total ?? hits.length} 条匹配 · 本次返回上限 ${data.max_tokens ?? 2000} tokens，本页估算 ${data.response_tokens ?? 0} tokens` +
          (data.next_offset !== null && data.next_offset !== undefined ? ` · 下一页 offset=${data.next_offset}` : "");
      }
      box.innerHTML = rows || `<div class="history-empty"><b>未找到匹配。</b>可区分：来源未采集、当前入口不可访问、查询无匹配。</div>`;
    } catch (error) {
      if (box) box.innerHTML = friendlyErrorHtml(error);
    }
  }

  async function reconnectPassportContext() {
    const button = $("btn-passport-reconnect");
    if (button) button.disabled = true;
    try {
      const body = { context_options: contextPlanOptions(), target: (S.passportAttach || {}).target || undefined };
      const data = await api("passport/context-reconnect", body);
      S.passportAttach = data;
      renderPassportAttach(data);
      toast((data.reconnect || {}).mode === "slim_new_thread" ? "已用精简上下文创建独立新线程（原线程与工作区保留）" : "已用精简上下文刷新受管入口（请开启新会话）");
    } catch (error) {
      const info = friendlyErrorInfo(error || {});
      toast("重新接手未完成：" + info.what);
      const box = $("passport-context-preview-result");
      if (box) { box.hidden = false; box.innerHTML = friendlyErrorHtml(error); }
    } finally {
      if (button) button.disabled = false;
    }
  }

  function mcpCheckLabel(check) {
    const reason = (check || {}).reason || "";
    return {
      structure_only: "仅做结构校验",
      unmanaged_entry: "非本工具写入",
      entry_mismatch: "条目已被改动",
      entry_not_owned: "非本工具写入",
      entry_missing: "条目缺失",
      invalid_entry: "条目结构无效",
      command_not_found: "命令不存在",
    }[reason] || reason || "未运行";
  }

  async function inspectPassportMcp() {
    const report = S.passportAttach;
    if (!report || !report.workspace) return;
    const inspectButton = $("btn-passport-mcp-inspect");
    const removeButton = $("btn-passport-mcp-remove");
    const runCheck = !!($("passport-mcp-run-check") || {}).checked;
    inspectButton.disabled = true;
    removeButton.disabled = true;
    $("passport-mcp-hint").textContent = runCheck ? "结构检查与自检中…" : "结构检查中…";
    try {
      const before = await api("passport/mcp-inspect", {
        workspace: report.workspace,
        run_check: runCheck,
      });
      if (before.status === "ok") {
        const check = before.check || {};
        const checkText = check.status === "ok"
          ? "，自检通过"
          : check.status === "not_run"
            ? "，未运行自检（" + mcpCheckLabel(check) + "）"
            : check.status === "unavailable"
              ? "，自检不可用"
              : "，自检失败";
        $("passport-mcp-hint").textContent = "配置正常" + checkText;
        return;
      }
      if (before.status === "unmanaged_entry") {
        $("passport-mcp-hint").textContent = runCheck
          ? "同名条目不是本工具写入；已拒绝运行自检，也未自动修复"
          : "同名条目不是本工具写入，未自动修复";
        return;
      }
      const stale = (before.stale || []).join("、") || before.status;
      $("passport-mcp-hint").textContent = "发现 " + stale + "，修复中…";
      const repaired = await api("passport/mcp-repair", {
        workspace: report.workspace,
        passport: S.passport || undefined,
        run_check: runCheck,
      });
      const after = repaired.after || {};
      if (after.status === "ok") {
        report.host_integrations = report.host_integrations || {};
        if (report.target === "cursor_workspace") report.cursor_integration = repaired.configure || {};
        else if (report.target === "antigravity_workspace") report.antigravity_integration = repaired.configure || {};
        else report.host_integrations.trae_mcp = repaired.configure || {};
        renderPassportAttach(report);
        const afterCheck = after.check || {};
        const suffix = afterCheck.status === "ok"
          ? "并自检通过"
          : afterCheck.status === "not_run"
            ? "（未运行自检：" + mcpCheckLabel(afterCheck) + "）"
            : "";
        const reloadName = report.target === "cursor_workspace" ? "Cursor" : report.target === "antigravity_workspace" ? "Antigravity" : "TRAE";
        $("passport-mcp-hint").textContent = "已修复" + suffix + `（重载 ${reloadName} 窗口后生效）`;
      } else {
        $("passport-mcp-hint").textContent = "修复后仍异常：" + ((after.stale || []).join("、") || after.status);
      }
    } catch (error) {
      $("passport-mcp-hint").textContent = "检查/修复未完成：" + friendlyErrorInfo(error || {}).what;
    } finally {
      inspectButton.disabled = false;
      removeButton.disabled = false;
    }
  }

  async function removePassportMcp() {
    const report = S.passportAttach;
    if (!report || !report.workspace) return;
    const button = $("btn-passport-mcp-remove");
    button.disabled = true;
    $("passport-mcp-hint").textContent = "移除中…";
    try {
      const result = await api("passport/mcp-remove", { workspace: report.workspace });
      $("passport-mcp-hint").textContent = result.status === "removed"
        ? "已移除"
        : result.status === "not_configured"
          ? "没有由本工具写入的配置"
          : "未发现可移除配置";
      if (report.host_integrations && report.host_integrations.trae_mcp && result.status === "removed") {
        report.host_integrations.trae_mcp.status = "removed";
      }
      if (report.target === "cursor_workspace" && report.cursor_integration && result.status === "removed") {
        report.cursor_integration.status = "removed";
        report.cursor_integration.written = false;
      }
      if (report.target === "antigravity_workspace" && report.antigravity_integration && result.status === "removed") {
        report.antigravity_integration.status = "removed";
        report.antigravity_integration.written = false;
      }
    } catch (error) {
      $("passport-mcp-hint").textContent = "移除未完成：" + friendlyErrorInfo(error || {}).what;
    } finally {
      button.disabled = false;
    }
  }

  async function runPassportAttach() {
    if (!S.passportInspect || S.busy) return;
    const target = $("passport-target").value;
    const body = { target };
    const model = $("passport-target-model").value.trim();
    const provider = $("passport-target-provider").value.trim();
    if (model) body.target_model = model;
    if (provider) body.target_model_provider = provider;
    if (target === "generic") {
      const out = $("passport-out").value.trim();
      if (!out) {
        showError($("passport-attach-error"), "请先选择空的输出目录（仅导出交接材料）。");
        return;
      }
      body.out = out;
    } else {
      const repo = $("passport-repo").value.trim();
      if (!repo) {
        showError(
          $("passport-attach-error"),
          "接手只支持关联真实项目：请选择包含项目源码的项目目录（优先 Git 仓库）。纯对话请在“会话中心”查看、搜索或归档。",
        );
        return;
      }
      body.repo = repo;
      const root = $("passport-root").value.trim();
      if (root) body.workspace_root = root;
      if (target === "trae_workspace" || target === "cursor_workspace" || target === "antigravity_workspace") {
        body.open = $("passport-open").checked;
        if (target === "trae_workspace") {
          const arm = $("passport-arm-hooks");
          if (arm && arm.checked) body.arm_trae_hooks = true;
        }
      }
    }
    const ctxOptions = contextPlanOptions();
    if (S.passportContextPreview && S.passportContextPreview.plan_sha256) {
      const keyOptions = { ...ctxOptions };
      delete keyOptions.plan_sha256;
      const previewBody = contextPreviewBody();
      previewBody.context_options = keyOptions;
      if (JSON.stringify(previewBody) === S.passportContextPreviewKey) {
        ctxOptions.plan_sha256 = S.passportContextPreview.plan_sha256;
      }
    }
    body.context_options = ctxOptions;
    hideError($("passport-attach-error"));
    const attachButton = $("btn-passport-attach");
    const originalAttachLabel = attachButton.textContent;
    attachButton.disabled = true;
    attachButton.textContent = target === "generic"
      ? "正在导出交接材料，请稍候"
      : target === "codex_thread"
        ? "正在新建 Codex 线程，请稍候"
        : "正在生成独立工作区，请稍候";
    try {
      let data;
      const busyText = target === "generic"
        ? "正在导出交接材料，请稍候"
        : target === "codex_thread"
          ? "正在新建 Codex 线程，请稍候"
          : "正在生成独立工作区，请稍候";
      try {
        data = await withBusy(
          busyText,
          () => api("passport/attach", body),
        );
      } catch (error) {
        if (
          error.code === "git_snapshot_requires_accept" &&
          body.accept_git_snapshot !== true
        ) {
          setPill($("passport-attach-pill"), "warn", "等待确认");
          toast("等待确认是否按交出时的快照恢复");
          attachButton.textContent = "等待确认…";
          const detail = error.detail && typeof error.detail === "object" ? error.detail : {};
          const layers = Array.isArray(detail.dirty_layers) ? detail.dirty_layers : [];
          const layerNames = layers.map((layer) => ({ staged: "暂存改动", unstaged: "未暂存改动", untracked: "新增未跟踪文件" }[layer] || layer));
          const scopeText = layerNames.length ? "涉及：" + layerNames.join("、") + "。" : "";
          const shaText = (value) => (value ? String(value).slice(0, 12) : "未记录");
          const versionState = detail.version_state || (detail.session_git_sha ? "mismatch" : "unknown");
          const confirmMessage = versionState === "unknown"
            ? "这段对话没有记录当时的代码版本。交接包保存了交出时的修改，是否在独立工作区恢复？" + scopeText
            : versionState === "mismatch"
              ? "交出时的代码版本与对话当时不同。继续后将恢复交出时的修改。" +
                "会话记录提交：" + shaText(detail.session_git_sha) + "；交出快照提交：" + shaText(detail.current_head) + "。" + scopeText
              : "交接包包含需要确认的代码修改。" + scopeText +
                "是否在独立工作区恢复交出时的修改？";
          // 兼容旧提示：当前仓库 HEAD 与会话不一致，是否按当前快照恢复？
          let answer;
          try {
            answer = await api("dialog/confirm", {
              title: versionState === "unknown" ? "确认恢复交出时的修改？" : "确认恢复交出时的快照？",
              message: confirmMessage,
              confirm_label: "按交出时的快照恢复",
              cancel_label: "取消",
            });
          } catch (dialogError) {
            if (dialogError.code === "cancelled") {
              showError(
                $("passport-attach-error"),
                "已取消恢复：未按当前快照恢复，未生成 attach。",
              );
              setPill($("passport-attach-pill"), "warn", "已取消");
              return;
            }
            throw dialogError;
          }
          if (!answer.confirmed) {
            showError(
              $("passport-attach-error"),
              "已取消恢复：未按当前快照恢复，未生成 attach。",
            );
            setPill($("passport-attach-pill"), "warn", "已取消");
            return;
          }
          body.accept_git_snapshot = true;
          attachButton.textContent = "正在生成独立工作区，请稍候";
          data = await withBusy(
            "正在生成独立工作区，请稍候",
            () => api("passport/attach", body),
          );
        } else {
          throw error;
        }
      }
      S.passportAttach = data;
      renderPassportAttach(data);
      const createdThread = data.target === "codex_thread" && data.native_session_created;
      const toastText = createdThread
        ? "已新建 Codex 线程：" + (((data.native_thread || {}).thread_id) || data.native_session || "")
        : data.workspace_mode === "plain"
          ? "旧版普通工作区（仅交接材料，不包含项目源码）"
          : data.target === "codex_thread"
            ? "Codex 新线程未完成"
            : "已接上 Agent（" + data.target + "）";
      toast(toastText);
      const mainScroll = document.querySelector(".main");
      if (mainScroll) mainScroll.scrollTop = 0;
    } catch (error) {
      if (error.code === "stale_context_plan") {
        S.passportContextPreview = null;
        S.passportContextPreviewKey = "";
        showFriendlyError($("passport-attach-error"), {
          code: "validation",
          message: "新会话加载内容已过期（来源、目标、长度限制、保留内容或入口发生变化），请重新预览后再接手。",
          detail: error.detail,
        });
      } else {
        showFriendlyError($("passport-attach-error"), error);
      }
      setPill($("passport-attach-pill"), "bad", "接上失败");
    } finally {
      attachButton.disabled = false;
      attachButton.textContent = originalAttachLabel;
    }
  }

  async function restorePassport() {
    try {
      const data = await api("passport/state", {});
      if (!data.passport || !data.inspect) return false;
      clearBundleUI();
      clearReceiveUI();
      S.passport = data.passport;
      S.passportInspect = data.inspect;
      S.passportAttach = data.attach || null;
      renderPassport();
      if (S.passportAttach) renderPassportAttach(S.passportAttach);
      setMode("b");
      showStep("open");
      return true;
    } catch (_) {
      return false;
    }
  }

  // ------------------------------------------------------------------
  // card
  // ------------------------------------------------------------------
  const TASK_STATUS = {
    in_progress: ["进行中", "warn"], done: ["已完成", "ok"], blocked: ["受阻", "bad"],
    not_started: ["未开始", "neutral"], unknown: ["未知", "neutral"],
  };
  const RULE_STATUS = {
    active: ["当前有效", "active"], superseded: ["已被取代", "superseded"],
    abandoned: ["已放弃", "abandoned"], unresolved: ["待确认", "unresolved"],
  };
  const METHOD = { auto_read: "自动读取", file_import: "文件导入", user_excerpt: "用户选定摘录" };
  const MODE = { ide_chat: "IDE 对话", desktop: "桌面端", cli: "CLI", solo: "SOLO", plugin: "插件", unknown: "未知" };

  function renderCard(handoff) {
    $("card-empty").hidden = true;
    $("card-body").hidden = false;
    setPill($("card-source"), "ok", "来自本次选中的包");
    renderTask(handoff);
    renderGit(handoff);
    renderSources(handoff);
    renderFrozen(handoff);
    renderRules(handoff);
  }

  function renderTask(handoff) {
    const task = handoff.current_task;
    const status = TASK_STATUS[task.status] || TASK_STATUS.unknown;
    const frozen = (task.frozen_tests || []).map((path) => `<span class="chip bad">${esc(path)}</span>`).join("") || '<span class="hint">无</span>';
    $("task-card").innerHTML = `
      <div class="meta-row">
        <span class="pill ${status[1]}">${status[0]}</span>
        <span class="pill neutral">用户已确认 · ${esc((task.confirmed_at || "").slice(0, 10))}</span>
        <span class="pill info">${handoff.rules.filter((rule) => rule.status === "active").length} 条当前规则</span>
      </div>
      <div class="task-title">${esc(task.title)}</div>
      <div class="subhead">已完成</div>
      <ul class="tight">${(task.completed || []).map((item) => `<li>${esc(item)}</li>`).join("")}</ul>
      <div class="subhead">剩余</div>
      <ul class="tight">${(task.remaining || []).map((item) => `<li>${esc(item)}</li>`).join("")}</ul>
      <div class="subhead">允许改动</div>
      <div class="chips">${(task.allowed_paths || []).map((path) => `<span class="chip">${esc(path)}</span>`).join("")}</div>
      <div class="subhead">不得改动</div>
      <ul class="tight">${(task.do_not_change || []).map((item) => `<li>${esc(item)}</li>`).join("")}</ul>
      <div class="subhead">冻结测试</div>
      <div class="chips">${frozen}</div>
      ${(task.open_questions || []).length ? `<div class="subhead">待确认问题</div><ul class="tight">${task.open_questions.map((item) => `<li>${esc(item)}</li>`).join("")}</ul>` : ""}
    `;
  }

  function renderGit(handoff) {
    const scene = handoff.git_scene;
    const staged = (scene.staged.files || []).map((row) => row.path);
    const unstaged = (scene.unstaged.files || []).map((row) => row.path);
    const untracked = (scene.untracked.files || []).filter((row) => row.selected).map((row) => row.path);
    const excluded = (scene.untracked.files || []).filter((row) => !row.selected).map((row) => row.path);
    const list = (items) => items.length ? items.map((path) => `<span class="chip">${esc(path)}</span>`).join("") : '<span class="hint">无</span>';
    $("git-card").innerHTML = `
      <h2>Git 现场与身份</h2>
      <div class="scene-list">
        <div class="scene-row"><span class="label">应用顺序</span><span class="value">${scene.apply_order.map(esc).join(" <span class='arrow'>→</span> ")}</span></div>
        <div class="scene-row"><span class="label">基线提交</span><span class="value"><code>${esc(scene.baseline_commit.short_sha)}</code> ${esc(scene.baseline_commit.subject)}</span></div>
        <div class="scene-row"><span class="label">根提交</span><span class="value"><code>${esc(scene.repository.root_commit_sha || "未记录")}</code></span></div>
        <div class="scene-row"><span class="label">接手方式</span><span class="value">代码项目一致时直接使用原目录；不一致时在代码项目外创建独立工作区，原目录保持原样。</span></div>
      </div>
      <div class="subhead">暂存 ${staged.length}</div><div class="chips">${list(staged)}</div>
      <div class="subhead">未暂存 ${unstaged.length}</div><div class="chips">${list(unstaged)}</div>
      <div class="subhead">选中新文件 ${untracked.length}</div><div class="chips">${list(untracked)}</div>
      ${excluded.length ? `<div class="subhead">未选中 / 不发送</div><div class="chips">${list(excluded)}</div>` : ""}
      <div class="subhead">快照指纹</div>
      <div class="mono" style="font-size:10.5px;word-break:break-all">${esc(scene.snapshot.fingerprint)}</div>
    `;
  }

  function renderSources(handoff) {
    const rows = handoff.source_and_scope.sources.map((source) => {
      const selected = source.sessions.filter((session) => session.selection && session.selection.selected).length;
      return `<div class="source-row">
        <div><div class="name">${esc(source.product)}</div><div class="ver">${esc(source.version)} · ${esc(source.distribution)} · ${esc(MODE[source.mode] || source.mode)} · ${esc(METHOD[source.access.method] || source.access.method)}</div></div>
        <div class="sel">选中 ${selected} / ${source.sessions.length}</div>
      </div>`;
    }).join("");
    const gaps = (handoff.source_and_scope.gaps || []).map((gap) => `<div>· ${esc(gap)}</div>`).join("");
    $("source-card").innerHTML = `<h2>来源与范围</h2>${rows}
      <div class="subhead">选择计数</div>
      <div class="hint">${esc(JSON.stringify(handoff.source_and_scope.selection_summary))}</div>
      <div class="gap-box"><b>证据缺口</b>${gaps}</div>`;
  }

  function renderFrozen(handoff) {
    const rows = (handoff.current_task.frozen_tests || []).map((path) => {
      const hash = ((S.health && S.health.baseline) ? "" : "") || "";
      return `<div class="source-row"><div><div class="name mono">${esc(path)}</div><div class="ver">冻结文件 · 字节不得变化</div></div><div class="sel">只读</div></div>`;
    }).join("");
    $("frozen-card").innerHTML = `<h2>冻结文件</h2>${rows}
      <div class="note" style="margin-top:12px">冻结测试可以由业务代码“接手前失败、接手后通过”，但文件字节不得变化。验收门会按 A 基线重新比对。</div>`;
  }

  function renderRules(handoff) {
    const options = [["all", "全部"], ["active", "当前有效"], ["history", "历史/待确认"]];
    $("rule-filter").innerHTML = options.map(([key, label]) => `<button type="button" data-filter="${key}" class="${S.activeFilter === key ? "on" : ""}">${label}</button>`).join("");
    $("rule-filter").querySelectorAll("button").forEach((button) => {
      button.addEventListener("click", () => { S.activeFilter = button.dataset.filter; renderRules(handoff); });
    });
    const rules = handoff.rules.filter((rule) => {
      if (S.activeFilter === "active") return rule.status === "active";
      if (S.activeFilter === "history") return rule.status !== "active";
      return true;
    });
    $("rule-count").textContent = `(${handoff.rules.length})`;
    $("rule-list").innerHTML = rules.map((rule) => {
      const status = RULE_STATUS[rule.status] || RULE_STATUS.active;
      return `<button type="button" class="rule ${rule.rule_id === S.activeRuleId ? "active" : ""}" data-rule="${esc(rule.rule_id)}">
        <div class="rule-top"><span class="rule-id">${esc(rule.rule_id)}</span><span class="rule-topic">${esc(rule.topic)}</span><span class="status-dot ${status[1]}">${status[0]}${rule.status === "superseded" && rule.superseded_by_rule_id ? " → " + esc(rule.superseded_by_rule_id) : ""}</span></div>
        <div class="rule-statement">${esc(rule.statement)}</div>
      </button>`;
    }).join("");
    $("rule-list").querySelectorAll(".rule").forEach((button) => {
      button.addEventListener("click", () => { S.activeRuleId = button.dataset.rule; renderRules(handoff); });
    });
    const active = $("rule-list").querySelector(".rule.active");
    if (active) active.scrollIntoView({ block: "nearest" });
    renderEvidence(handoff);
  }

  function highlight(text, span) {
    if (!span || typeof span.start !== "number") return esc(text);
    return esc(text.slice(0, span.start)) + "<mark>" + esc(text.slice(span.start, span.end)) + "</mark>" + esc(text.slice(span.end));
  }

  function renderEvidence(handoff) {
    const indexes = S.indexes;
    const rule = indexes.ruleById[S.activeRuleId];
    if (!rule) return;
    const status = RULE_STATUS[rule.status] || RULE_STATUS.active;
    let html = `<div class="evidence-title">${esc(rule.rule_id)} · ${esc(rule.topic)}
      <span class="status-dot ${status[1]}">${status[0]}</span></div>
      <div class="evidence-statement">${esc(rule.statement)}</div>`;
    if (rule.rationale) html += `<div class="evidence-meta">理由：${esc(rule.rationale)}</div>`;
    for (const ref of rule.evidence_refs) {
      const source = indexes.sourceIndex[ref.source_id];
      const session = indexes.sessionIndex[ref.source_id + "::" + ref.session_id];
      const message = indexes.messageIndex[ref.source_id + "::" + ref.session_id + "::" + ref.message_id];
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
  // repo preflight and receive
  // ------------------------------------------------------------------
  function bindRepoInputs() {
    const saved = store.get("at.host.paths", {});
    $("repo-path").value = saved.repo || "";
    $("root-path").value = saved.root || "";
    const persist = () => store.set("at.host.paths", {
      repo: $("repo-path").value.trim(),
      root: $("root-path").value.trim(),
    });
    ["repo-path", "root-path"].forEach((id) => {
      $(id).addEventListener("input", () => {
        persist();
        S.epoch += 1;
        clearReceiveUI();
        if ($("btn-plan")) {
          $("btn-plan").disabled = !(S.bundle && $("repo-path").value.trim());
          $("plan-hint").textContent = $("btn-plan").disabled ? "先打开交接包并选择代码项目。" : "检查过程只读，不创建、不删除、不重置。";
        }
      });
    });
    persist();
  }

  async function pickDirectory(kind, targetId) {
    try {
      const data = await api("dialog/directory", { kind });
      $(targetId).value = data.path;
      $(targetId).dispatchEvent(new Event("input", { bubbles: true }));
    } catch (error) {
      if (error.code !== "cancelled") toast(error.message);
    }
  }

  async function pickFile(kind, targetId) {
    try {
      const data = await api("dialog/file", { kind });
      $(targetId).value = data.path;
      $(targetId).dispatchEvent(new Event("input", { bubbles: true }));
    } catch (error) {
      if (error.code !== "cancelled") toast(error.message);
    }
  }

  async function pickBundleFolder() {
    try {
      const data = await api("dialog/directory", { kind: "bundle_dir" });
      await openBundle(data.path);
    } catch (error) {
      if (error.code !== "cancelled") toast(error.message);
    }
  }

  // ------------------------------------------------------------------
  // TRAE first-connect guide (in-page modal; never navigates away)
  // ------------------------------------------------------------------
  const GUIDE_STATUS_LABEL = {
    ok: "就绪", verified: "已验证", ready: "待操作", missing: "未检测到",
    need_project: "待选项目", pending: "待验证", waiting: "待完成",
  };

  function openTraeGuideModal() {
    const modal = $("trae-guide-modal");
    if (!modal) return;
    modal.hidden = false;
    loadTraeGuide(true);
  }

  function closeTraeGuideModal() {
    const modal = $("trae-guide-modal");
    if (modal) modal.hidden = true;
    if (S.traeGuide.scanTimer) {
      clearTimeout(S.traeGuide.scanTimer);
      S.traeGuide.scanTimer = null;
    }
  }

  function guideResult(html) {
    const node = $("trae-guide-result");
    if (node) node.innerHTML = html;
  }

  async function loadTraeGuide(force) {
    const steps = $("trae-guide-steps");
    if (!steps) return null;
    if (force || !S.traeGuide.data) {
      steps.innerHTML = '<div class="empty">正在检测 TRAE 与项目…</div>';
    }
    try {
      const data = await api("unified/trae-connect-guide", {});
      S.traeGuide.data = data;
      renderTraeGuide();
      return data;
    } catch (error) {
      steps.innerHTML = '<div class="empty">读取首次连接引导失败：' + esc(error.message) + "</div>";
      guideResult("读取失败：" + esc(error.message));
      return null;
    }
  }

  function renderTraeGuide() {
    const g = S.traeGuide.data;
    if (!g) return;
    const steps = $("trae-guide-steps");
    if (steps) {
      steps.innerHTML = (g.steps || []).map((step, index) => {
        const cls = ["ok", "verified"].includes(step.status) ? "ok"
          : ["missing", "need_project"].includes(step.status) ? "warn" : "";
        const label = GUIDE_STATUS_LABEL[step.status] || step.status || "";
        return '<div class="guide-modal-step ' + cls + '"><span class="num">' + (index + 1) + "</span>" +
          '<div><div class="guide-modal-step-title"><b>' + esc(step.label) + '</b><span class="pill ' +
          (cls === "ok" ? "ok" : cls === "warn" ? "warn" : "neutral") + '">' + esc(label) + "</span></div>" +
          '<div class="guide-modal-step-detail">' + esc(step.detail || "") + "</div></div></div>";
      }).join("");
    }
    const select = $("trae-guide-project");
    if (select) {
      const prev = select.value;
      const projects = g.projects || [];
      if (!projects.length) {
        select.innerHTML = '<option value="">暂无可接入项目（请先点“扫描本机来源”）</option>';
        select.disabled = true;
      } else {
        select.disabled = false;
        select.innerHTML = projects.map((p) =>
          '<option value="' + esc(p.id) + '">' + esc(p.name || p.root_path) +
          (p.managed ? "（已连接）" : "") + "</option>"
        ).join("");
        if (prev && projects.some((p) => p.id === prev)) select.value = prev;
      }
    }
    const connected = $("trae-guide-connected");
    if (connected) {
      const rows = (g.projects || []).filter((p) => p.managed || p.registered_for_uninstall);
      connected.innerHTML = rows.length
        ? '<div class="guide-connected-title">已接入项目</div>' + rows.map((p) =>
            '<div class="guide-connected-row"><div><b>' + esc(p.name || p.root_path) + "</b>" +
            '<div class="hint"><code>' + esc(p.root_path) + "</code> · " +
            (p.managed ? "管理条目已存在" : "待解除") + "</div></div>" +
            '<button class="btn ghost small" type="button" data-trae-guide-disconnect="' +
            esc(p.id) + '">断开连接</button></div>'
          ).join("")
        : "";
    }
    const hasProjects = (g.projects || []).length > 0;
    ["btn-trae-guide-preview", "btn-trae-guide-connect"].forEach((id) => {
      const btn = $(id);
      if (btn) btn.disabled = S.traeGuide.busy || !hasProjects;
    });
    ["btn-trae-guide-refresh", "btn-trae-guide-scan"].forEach((id) => {
      const btn = $(id);
      if (btn) btn.disabled = S.traeGuide.busy && id === "btn-trae-guide-scan";
    });
  }

  async function traeGuidePreview() {
    const select = $("trae-guide-project");
    const projectId = select ? select.value : "";
    if (!projectId) { toast("请先选择项目"); return; }
    if (S.traeGuide.busy) return;
    S.traeGuide.busy = true;
    renderTraeGuide();
    guideResult("正在生成配置预览…");
    try {
      const data = await api("unified/trae-connect-preview", { project_id: projectId });
      guideResult("<b>预览（未写入）</b>：目标 <code>" + esc(data.config_path) + "</code> · " +
        (data.would_modify ? "将新增/更新管理条目并备份原配置" : "现有配置已包含相同条目，无需修改") +
        "<br>事件：" + esc((data.events || []).join("、")) +
        "<br>命令：<code>" + esc(data.command || "") + "</code>");
    } catch (error) {
      guideResult("预览失败：" + esc(error.message));
      toast("预览自动采集配置失败：" + error.message);
    } finally {
      S.traeGuide.busy = false;
      renderTraeGuide();
    }
  }

  async function traeGuideConnect() {
    const select = $("trae-guide-project");
    const projectId = select ? select.value : "";
    if (!projectId) { toast("请先选择项目"); return; }
    if (S.traeGuide.busy) return;
    S.traeGuide.busy = true;
    renderTraeGuide();
    guideResult("正在写入所选项目的 TRAE 自动采集配置…");
    try {
      const data = await api("unified/trae-connect", { project_id: projectId, confirm: true });
      S.traeGuide.busy = false;
      await loadTraeGuide(true);
      guideResult("<b>已连接</b>：<code>" + esc(data.config_path) + "</code>" +
        " · 变更 " + (data.changed ? "是" : "否（条目已存在）") +
        (data.backup ? " · 原配置备份 <code>" + esc(data.backup) + "</code>" : "") +
        "<br>后续真实事件接收后会自动更新“已接收事件”状态；卸载时会读取卸载清单解除本工具条目。");
      toast("已连接所选项目的 TRAE 自动采集");
    } catch (error) {
      guideResult("连接失败：" + esc(error.message));
      toast("连接 TRAE 自动采集失败：" + error.message);
    } finally {
      S.traeGuide.busy = false;
      renderTraeGuide();
    }
  }

  async function traeGuideDisconnect(projectId) {
    if (!projectId || S.traeGuide.busy) return;
    S.traeGuide.busy = true;
    renderTraeGuide();
    guideResult("正在断开并移除 AgentTransfer 管理条目…");
    try {
      const data = await api("unified/trae-disconnect", { project_id: projectId });
      S.traeGuide.busy = false;
      await loadTraeGuide(true);
      guideResult("<b>已断开连接</b>：移除 " + esc(data.removed == null ? 0 : data.removed) +
        " 条管理条目，保留用户原有配置；配置 <code>" + esc(data.config_path) + "</code>");
      toast("已断开所选项目的 TRAE 自动采集");
    } catch (error) {
      guideResult("断开失败：" + esc(error.message));
      toast("断开 TRAE 自动采集失败：" + error.message);
    } finally {
      S.traeGuide.busy = false;
      renderTraeGuide();
    }
  }

  async function scanForTraeGuide() {
    if (S.traeGuide.busy) return;
    S.traeGuide.busy = true;
    renderTraeGuide();
    guideResult("正在扫描本机来源（Claude / Codex / TRAE）…");
    try {
      const started = await api("unified/scan", {});
      const job = started.job || started;
      if (!job.id) throw new Error("后端未返回扫描任务 ID");
      const poll = async () => {
        try {
          const current = await api("unified/job", { job_id: job.id });
          const status = String(current.status || "").toLowerCase();
          if (["queued", "running", "pending"].includes(status)) {
            guideResult("正在扫描本机来源：" + esc(current.message || current.stage || current.status || "进行中") + "…");
            S.traeGuide.scanTimer = setTimeout(poll, 700);
            return;
          }
          S.traeGuide.busy = false;
          await loadTraeGuide(true);
          guideResult(status === "failed"
            ? "扫描失败：" + esc(current.error || current.message || "未知错误")
            : "扫描完成，可选择项目先预览再确认接入。");
        } catch (error) {
          S.traeGuide.busy = false;
          await loadTraeGuide(true);
          guideResult("读取扫描状态失败：" + esc(error.message));
        }
      };
      S.traeGuide.scanTimer = setTimeout(poll, 700);
    } catch (error) {
      S.traeGuide.busy = false;
      renderTraeGuide();
      guideResult("扫描启动失败：" + esc(error.message));
    }
  }

  function renderPlan(plan) {
    $("plan-card").hidden = false;
    const info = DECISIONS[plan.decision] || DECISIONS.error;
    setPill($("plan-pill"), info.cls, info.label);
    $("plan-decision").className = "decision " + info.cls;
    $("plan-decision").innerHTML = `<b>${esc(plan.action_label)}</b>${esc(plan.reason)}`;
    const repo = plan.repo || {};
    const status = repo.status || {};
    keysGrid($("plan-facts"), [
      ["代码项目", repo.path || "—"],
      ["当前提交", repo.head ? repo.head : "—"],
      ["分支", repo.branch || "—"],
      ["初始提交", (repo.root_commits || []).join("、") || "—"],
      ["身份核对", (plan.identity || {}).result || "—"],
      ["独立工作区配置", repo.is_git ? (repo.worktree_config === true ? "已开启（可安装提交钩子）" : "未开启（需勾选后开启）") : "—"],
      ["当前已暂存", (status.staged || []).length + " 个"],
      ["当前未暂存", (status.unstaged || []).length + " 个"],
      ["当前新增文件", (status.untracked || []).length + " 个"],
      ["预计独立工作区", plan.workspace || "—"],
      ["交接材料目录", plan.target.handoff_dir],
    ]);
    $("plan-diffs-wrap").hidden = !(plan.diffs && plan.diffs.length);
    $("plan-diffs").innerHTML = (plan.diffs || []).map((diff) => `<li>${esc(diff)}</li>`).join("");
    $("plan-target").innerHTML = `<b>目标路径（检查阶段不创建）：</b>
      <div class="path-list">
        <div class="row"><span class="k">工作区</span><code>${esc(plan.workspace || "—")}</code></div>
        <div class="row"><span class="k">材料目录</span><code>${esc(plan.target.materials)}</code></div>
        <div class="row"><span class="k">报告</span><code>${esc(plan.target.report_path)}</code></div>
        ${plan.decision === "existing_progress" ? `<div class="row"><span class="k">已有进度</span><code>领先基线 ${(plan.progress || {}).commits_ahead || 0} 个提交；暂存 ${((plan.progress || {}).staged || []).length}、未暂存 ${((plan.progress || {}).unstaged || []).length}、未跟踪 ${((plan.progress || {}).untracked || []).length}</code></div>` : ""}
      </div>`;
    const warnings = plan.warnings || [];
    $("plan-warnings").hidden = !warnings.length;
    $("plan-warnings").innerHTML = warnings.map(esc).join("<br>");
    const showWorktreeOpt = plan.can_apply && repo.worktree_config === false
      && (plan.decision === "worktree" || plan.workspace === (plan.target || {}).worktree);
    $("worktree-config-opt").hidden = !showWorktreeOpt;
    if (showWorktreeOpt) $("enable-worktree-config").checked = true;
    $("btn-continue").hidden = plan.decision !== "existing_progress";
    $("btn-apply").hidden = !plan.can_apply;
    if (plan.can_apply) {
      $("btn-apply").className = plan.decision === "existing_progress" ? "btn ghost" : "btn primary";
      $("btn-apply").textContent = plan.decision === "existing"
        ? "确认并直接使用原目录"
        : plan.decision === "worktree"
          ? "确认并在独立工作区恢复"
          : "重新核对并刷新报告（不覆盖）";
    }
    $("btn-plan").disabled = false;
    updateStatus();
  }

  async function runPlan() {
    const repo = $("repo-path").value.trim();
    if (!S.bundle) {
      showError($("repo-error"), "还没有打开交接包。");
      return;
    }
    if (!repo) {
      showError($("repo-error"), "还没有选择 B 的仓库。");
      return;
    }
    hideError($("repo-error"));
    hideError($("plan-warnings"));
    const my = S.epoch;
    try {
      const plan = await withBusy("正在检查接手条件（不写入任何文件）…", () => api("receive/plan", {
        repo,
        workspace_root: $("root-path").value.trim(),
      }));
      if (my !== S.epoch) return;
      S.plan = plan;
      S.report = null;
      S.reportPath = "";
      S.workspace = "";
      S.guard = null;
      renderPlan(plan);
      toast("检查完成：" + (DECISIONS[plan.decision] || DECISIONS.error).label);
    } catch (error) {
      if (my !== S.epoch) return;
      showError($("repo-error"), error.message, error.detail);
      updateStatus();
    }
  }

  function applyConfirmMessage(plan) {
    if (plan.decision === "existing_progress") {
      return "已有可核实的接手进度：\n" + plan.workspace +
        "\n\n继续会重新核对报告并返回实际路径，不会覆盖文件、不会重置 HEAD、不会重新应用补丁。\n\n继续吗？";
    }
    if (plan.decision === "worktree") {
      return "将在这个路径创建独立工作区：\n" + plan.workspace +
        "\n\nB 的原仓库不会被写入；恢复后逐层回读校验。\n\n继续吗？";
    }
    return "现场与交接完全一致，将直接使用这个已有目录：\n" + plan.workspace +
      "\n\n不会创建独立工作区。继续吗？";
  }

  async function runApply() {
    const plan = S.plan;
    if (!plan || !plan.plan_id) return;
    const enableWorktreeConfig = !$("worktree-config-opt").hidden
      && $("enable-worktree-config").checked;
    let confirmed = false;
    try {
      let message = applyConfirmMessage(plan);
      if (enableWorktreeConfig) {
        message += "\n\n同时会开启该仓库的独立工作区配置（修改 .git/config），用于安装提交钩子。";
      }
      const answer = await api("dialog/confirm", { title: "确认恢复？", message });
      confirmed = answer.confirmed;
    } catch (error) {
      if (error.code !== "cancelled") toast(error.message);
      return;
    }
    if (!confirmed) {
      toast("已取消恢复；未写入任何文件");
      return;
    }
    const my = S.epoch;
    $("apply-result").hidden = true;
    $("apply-output").hidden = true;
    try {
      const data = await withBusy("正在恢复并逐层回读…", () => api("receive/apply", {
        plan_id: plan.plan_id,
        enable_worktree_config: enableWorktreeConfig,
      }));
      if (my !== S.epoch) return;
      renderApplyResult(data);
      if (data.report && data.report.result === "success") {
        S.report = data.report;
        S.reportPath = data.report_path || "";
        S.workspace = (data.report.next || {}).open_directory || "";
        S.guard = data.guard || null;
        S.plan = null;
        await renderContinue();
        markStep("repo");
        showStep("continue");
        toast(data.report.repeat ? "已继续已有接手进度" : "恢复完成，已切换为实际路径");
      } else if (data.status === "blocked") {
        toast("后端已阻止恢复；没有覆盖已有目录");
      } else {
        toast("恢复未完成；工作区与输出已保留");
      }
      updateStatus();
    } catch (error) {
      if (my !== S.epoch) return;
      showError($("repo-error"), error.message, error.detail);
    }
  }

  function renderApplyResult(data) {
    const box = $("apply-result");
    box.hidden = false;
    const ok = data.status === "success";
    const warn = data.status === "partial" || data.status === "blocked";
    box.className = "next-step";
    box.innerHTML = `<b>${ok ? (data.report && data.report.repeat ? "已继续已有接手进度。" : "恢复成功。") : warn ? "后端没有完成全部写入，已保留可核实现场。" : "恢复失败。"}</b>
      <div class="hint" style="margin-top:6px">状态：${esc(data.status)} · 退出码 ${esc(String(data.exit_code))}${data.timeout ? " · 超时" : ""}</div>
      ${data.report_path ? `<div class="hint">报告：<code>${esc(data.report_path)}</code></div>` : ""}
      ${data.workspace_preserved ? '<div class="hint">工作区已保留；先用下面的输出核对实际路径，再决定下一步。</div>' : ""}
      ${data.log_path ? `<div class="hint">终端输出日志：<code>${esc(data.log_path)}</code></div>` : ""}`;
    $("apply-output").hidden = false;
    $("apply-output").textContent = data.output_tail || data.stdout || "";
  }

  async function runContinue() {
    const plan = S.plan;
    if (!plan || plan.decision !== "existing_progress") return;
    const my = S.epoch;
    try {
      const data = await withBusy("核对已有接手进度…", () => api("receive/continue", { plan_id: plan.plan_id }));
      if (my !== S.epoch) return;
      S.report = data.report;
      S.reportPath = data.report_path || "";
      S.workspace = data.workspace || ((data.report.next || {}).open_directory || "");
      S.guard = data.guard || null;
      S.plan = null;
      await renderContinue();
      markStep("repo");
      showStep("continue");
      toast("已继续上次接手；代码和提交保持原样");
      updateStatus();
    } catch (error) {
      if (my !== S.epoch) return;
      showError($("repo-error"), error.message, error.detail);
    }
  }

  // ------------------------------------------------------------------
  // continue view
  // ------------------------------------------------------------------
  function actualPaths() {
    const report = S.report || {};
    const next = report.next || {};
    return {
      workspace: next.open_directory || S.workspace || "",
      instruction: next.instruction_file || "",
      handoff: next.handoff_md || "",
      evidence: next.evidence_md || "",
      materials: (report.materials || {}).path || "",
      report: S.reportPath || "",
    };
  }

  function workspaceCheckCommand(workspace) {
    const path = quote(workspace, "<实际工作区>");
    const gate = quote(((S.health || {}).tools || "") + "\\review_gate.py", "<tools>\\review_gate.py");
    const baseline = quote((S.health || {}).baseline || "", "baseline\\source-baseline.json");
    const out = quote(((S.health || {}).runtime || "") + "\\accept\\workspace-check.json", "<runtime>\\accept\\workspace-check.json");
    return `python ${gate} --check workspace --repo ${path} --baseline ${baseline} --out ${out}`;
  }

  function firstCommitCommand(workspace, commit) {
    const path = quote(workspace, "<实际工作区>");
    const gate = quote(((S.health || {}).tools || "") + "\\review_gate.py", "<tools>\\review_gate.py");
    const baseline = quote((S.health || {}).baseline || "", "baseline\\source-baseline.json");
    const out = quote(((S.health || {}).runtime || "") + "\\accept\\first-commit.json", "<runtime>\\accept\\first-commit.json");
    const sha = isSha(commit) ? commit.trim() : "<首次提交 SHA>";
    return `python ${gate} --check first-commit --repo ${path} --commit ${sha} --baseline ${baseline} --out ${out}`;
  }

  function commandList() {
    const paths = actualPaths();
    const commit = ($("commit-input").value || "").trim();
    const checkCommand = () => (S.health && S.health.frozen)
      ? "（无需命令行）在“验收与记录”页点按钮运行；单文件应用已内置后端。"
      : workspaceCheckCommand(paths.workspace);
    const firstCommand = () => (S.health && S.health.frozen)
      ? "（无需命令行）在“验收与记录”页填入 SHA 后点按钮运行；单文件应用已内置后端。"
      : firstCommitCommand(paths.workspace, commit);
    return [
      ["核对实际工作区", "路径来自 receive-report.json；先看 HEAD 与 status，不要 reset。", `git -C ${quote(paths.workspace, "<实际工作区>")} rev-parse HEAD\ngit -C ${quote(paths.workspace, "<实际工作区>")} status --porcelain`],
      ["工作区检查（提交前）", "后端按钮会直接运行；这里是同一条命令的手工复现。", checkCommand()],
      ["指定首次提交验收（提交后）", "填入 40 位首次提交 SHA；会检查单父、父=基线、范围、冻结文件，并用独立副本实跑测试。", firstCommand()],
    ];
  }

  function renderCommands() {
    const list = commandList();
    $("command-list").innerHTML = list.map((item, index) => `
      <li class="command-item">
        <div class="command-head"><span class="n">${index + 1}</span><b>${esc(item[0])}</b><button class="btn ghost copy" type="button" data-copy="${index}">复制</button></div>
        <div class="command-body"><div class="hint" style="margin-bottom:6px">${esc(item[1])}</div><div class="codeblock">${esc(item[2])}</div></div>
      </li>`).join("");
    $("command-list").querySelectorAll("[data-copy]").forEach((button) => {
      button.addEventListener("click", () => copyText(list[Number(button.dataset.copy)][2], "命令"));
    });
    $("btn-copy-commands").onclick = () => copyText(list.map((item) => item[2]).join("\n"), "全部命令");
  }

  function missingStatusClass(status) {
    const value = String(status || "").toLowerCase();
    if (["full", "known", "verified", "ok"].includes(value)) return "ok";
    if (["missing", "unavailable", "unknown", "legacy_unknown", "failed"].includes(value)) return "bad";
    return "warn";
  }

  function renderMissingLayers(items) {
    const rows = Array.isArray(items) ? items : [];
    const panel = $("continue-missing-panel");
    panel.hidden = false;
    const count = $("continue-missing-count");
    count.className = "pill " + (rows.length ? "warn" : "ok");
    count.textContent = rows.length ? `${rows.length} 层非原样` : "全部原样";
    if (!rows.length) {
      $("continue-missing-list").innerHTML = `
        <div class="missing-row">
          <b>没有发现未搬过来的层。</b>
          <div class="impact">仍然建议先读接手卡、规则和验证命令，再改代码。</div>
        </div>`;
      return;
    }
    $("continue-missing-list").innerHTML = rows.map((item) => `
      <div class="missing-row">
        <div class="missing-row-head">
          <b>${esc(item.label || item.layer || "未知层")}</b>
          <span class="pill ${missingStatusClass(item.status)}">${esc(item.status || "missing")}</span>
        </div>
        <div>${esc(item.detail || "")}</div>
        <div class="impact">这意味着：${esc(item.impact || "")}</div>
      </div>`).join("");
  }

  async function renderContinue() {
    const report = S.report;
    if (!report) return;
    $("continue-env-bar").hidden = true;
    const paths = actualPaths();
    $("continue-empty").hidden = true;
    $("continue-body").hidden = false;
    const missing = Array.isArray(report.missing_layers)
      ? report.missing_layers
      : (S.bundle && Array.isArray(S.bundle.missing_layers) ? S.bundle.missing_layers : null);
    if (missing) renderMissingLayers(missing);
    else clearMissingPanel();
    setPill($("report-mode"), "info", (report.scene || {}).decision || "unknown");
    keysGrid($("continue-facts"), [
      ["result", report.result],
      ["handoff_id", report.handoff_id],
      ["包 SHA-256", String((report.bundle || {}).sha256 || "")],
      ["恢复模式", (report.scene || {}).decision],
      ["工作区 HEAD", (report.scene || {}).head || (report.progress || {}).head || "未知"],
      ["报告文件", paths.report],
    ]);
    $("continue-paths").innerHTML = [
      ["工作区", paths.workspace],
      ["接手指令", paths.instruction],
      ["接手卡", paths.handoff],
      ["证据原文", paths.evidence],
      ["材料目录", paths.materials],
    ].map(([key, value]) => `<div class="row"><span class="k">${esc(key)}</span><code>${esc(value || "—")}</code></div>`).join("");
    const progress = report.progress || {};
    const repeat = report.repeat === true;
    setPill($("progress-pill"), repeat ? "warn" : "ok", repeat ? "已有接手进度" : "新恢复");
    keysGrid($("progress-facts"), [
      ["领先基线", (progress.commits_ahead || 0) + " 个提交"],
      ["暂存", String((progress.staged || []).length) + " 个文件"],
      ["未暂存", String((progress.unstaged || []).length) + " 个文件"],
      ["未跟踪", String((progress.untracked || []).length) + " 个文件"],
      ["B 原目录", (report.scene || {}).b_original_unchanged === true ? "未变（apply 报告）" : "见报告"],
    ]);
    $("progress-note").textContent = repeat
      ? "目标目录在 apply 开始前已存在，后端保留了其中的文件、暂存、未暂存和提交。继续使用这个工作区；不要再次 apply，不要 reset。"
      : "这是本次新恢复的工作区。三层恢复已逐层回读通过后再交给页面。";
    $("btn-open-trae").disabled = false;
    $("btn-open-trae").textContent = "用 TRAE 打开";
    $("btn-run-workspace").disabled = false;
    $("btn-run-first").disabled = !isSha($("commit-input").value.trim());
    $("workspace-check-hint").textContent = "将使用报告里的实际工作区运行。";
    $("first-commit-hint").textContent = "填入 40 位 SHA 后可运行。";
    renderCommands();
    $("prompt-path").textContent = "读取：" + (paths.instruction || "（报告未提供）");
    await loadPrompt();
    renderGuard();
    markStep("continue");
    updateStatus();
  }

  function guardSourceLabel(source) {
    return {
      initial: "恢复初检",
      host_run: "手动运行",
      hook: "提交钩子",
    }[source] || "无";
  }

  function guardResultView(latest, commandChecks) {
    const result = String((latest || {}).result || "not_run");
    const ran = (latest || {}).commands_ran === true;
    const checks = Number((latest || {}).command_checks || commandChecks || 0);
    if (result === "pass") {
      if (ran) return { cls: "ok", text: "守卫通过（命令已运行）", note: "" };
      if (checks > 0) {
        return {
          cls: "warn",
          text: "静态检查未发现问题（命令未运行）",
          note: "",
        };
      }
      return { cls: "warn", text: "静态检查未发现问题（无命令检查）", note: "handoff 没有命令检查。" };
    }
    if (result === "fail") {
      return {
        cls: "bad",
        text: ran ? "未通过（命令已运行）" : "未通过（静态检查）",
        note: "",
      };
    }
    if (result === "error") {
      return {
        cls: "bad",
        text: "运行出错",
        note: (latest || {}).error || "守卫报告不可用。",
      };
    }
    return { cls: "neutral", text: "未运行", note: "" };
  }

  function renderGuardFailures(latest) {
    const box = $("guard-failures");
    if (!box) return;
    const failed = Array.isArray(latest.failed_checks) ? latest.failed_checks : [];
    const reasons = Array.isArray(latest.blocked_reasons) ? latest.blocked_reasons : [];
    if (!failed.length && !reasons.length) {
      box.hidden = true;
      box.innerHTML = "";
      return;
    }
    box.hidden = false;
    const rows = failed.map((check) => {
      const refs = Array.isArray(check.rule_refs) && check.rule_refs.length
        ? check.rule_refs.join(", ")
        : "（无）";
      return `<div class="guard-failure">
        <div class="guard-failure-head"><code>${esc(check.check_id || "?")}</code><span class="pill bad">失败</span></div>
        <div class="hint">${esc(check.kind || "")}${check.target ? " · " + esc(check.target) : ""}</div>
        <div class="hint">${esc(check.detail || "")}</div>
        <div class="hint">rule_refs：${esc(refs)}</div>
      </div>`;
    }).join("");
    const reasonRows = reasons.length
      ? `<div class="guard-failure"><div class="guard-failure-head"><code>blocked_reasons</code><span class="pill bad">阻止</span></div>${reasons.map((reason) => `<div class="hint">${esc(reason)}</div>`).join("")}</div>`
      : "";
    box.innerHTML = `<h3>失败检查</h3>${rows}${reasonRows}`;
  }

  const GUARD_COMMAND_LIMIT = 10;

  function guardCommandList(guard) {
    const commands = (guard || {}).commands_to_run;
    return Array.isArray(commands)
      ? commands.filter((item) => item && typeof item === "object")
      : [];
  }

  function clipCommandText(value, limit) {
    const text = String(value == null ? "" : value);
    return text.length <= limit ? text : text.slice(0, limit - 1) + "…";
  }

  function renderGuardCommands(guard) {
    const box = $("guard-commands");
    if (!box) return;
    const commands = guardCommandList(guard);
    if (!commands.length) {
      box.hidden = true;
      box.innerHTML = "";
      return;
    }
    const shown = commands.slice(0, GUARD_COMMAND_LIMIT);
    const rows = shown.map((item) => `<div class="guard-command">
      <div class="guard-failure-head"><code>${esc(item.command_id || "?")}</code><span class="pill info">将执行</span></div>
      <div class="mono" style="white-space:pre-wrap;word-break:break-all">${esc(item.command || "")}</div>
      <div class="hint">项目所在目录：${esc(item.cwd || "—")}</div>
      <div class="hint">期望：${esc(item.expected || "—")}</div>
    </div>`).join("");
    const rest = commands.length - shown.length;
    box.hidden = false;
    box.innerHTML = `<h3>运行项目验证将执行（${commands.length} 条）</h3>${rows}${rest > 0 ? `<div class="hint">还有 ${rest} 条（完整列表见验证报告的技术详情）。</div>` : ""}`;
  }

  function guardConfirmMessage(guard) {
    const commands = guardCommandList(guard);
    if (!commands.length) {
      return "运行项目验证会执行交接包里记录的命令检查。\n\n只在接收报告记录的工作区运行，不是提交钩子。继续吗？";
    }
    const lines = ["运行项目验证会执行以下命令（工作区：接收报告记录的代码项目）：", ""];
    let shown = 0;
    const maxEntries = Math.min(GUARD_COMMAND_LIMIT, commands.length);
    for (let index = 0; index < maxEntries; index += 1) {
      const item = commands[index];
      const block = `${index + 1}. [${item.command_id || "?"}] ${clipCommandText(item.command, 220)}
   项目所在目录：${clipCommandText(item.cwd, 160)}
   期望：${clipCommandText(item.expected, 160)}`;
      if ((lines.join("\n") + "\n" + block).length > 3500) break;
      lines.push(block);
      shown += 1;
    }
    const rest = commands.length - shown;
    if (rest > 0) {
      lines.push("", `还有 ${rest} 条未在弹窗显示；完整列表见接收报告的 commands_to_run。`);
    }
    lines.push("", "继续吗？");
    return lines.join("\n");
  }

  function renderGuard() {
    const card = $("guard-card");
    if (!card) return;
    const guard = S.guard || {};
    const compiled = guard.compiled === true;
    const hook = guard.hook || {};
    const latest = guard.latest || {};
    const commandChecks = Number(guard.command_check_count || 0);
    const state = !compiled
      ? ["bad", "未编译"]
      : (hook.installed === true ? ["ok", "钩子已安装"] : ["warn", "仅手动守卫"]);
    setPill($("guard-state"), state[0], state[1]);
    const alertBox = $("guard-hook-alert");
    if (alertBox) {
      const blocked = compiled && hook.installed !== true && hook.blocked_reason === "worktree_config_disabled";
      alertBox.hidden = !blocked;
      alertBox.innerHTML = blocked ? `<b>提交钩子未安装：当前仓库默认没有提交拦截。</b>
        <div>${esc(hook.reason || "独立工作区配置未开启。")}</div>
        ${hook.enable_command ? `<div class="mono" style="margin-top:6px;word-break:break-all">${esc(hook.enable_command)}</div>` : ""}
        <div class="inline-actions" style="margin-top:8px">
          ${hook.enable_command ? '<button class="btn ghost" id="btn-copy-enable" type="button">复制开启命令</button>' : ""}
          <button class="btn ghost" id="btn-replan-hook" type="button">去重新检查</button>
        </div>
        <div class="hint" style="margin-top:6px">重新检查时保持勾选“开启独立工作区配置”，再点下方主按钮即可安装；重复接手不会覆盖代码和提交。</div>` : "";
      const copyBtn = $("btn-copy-enable");
      if (copyBtn) copyBtn.addEventListener("click", () => copyText(hook.enable_command, "开启命令"));
      const replanBtn = $("btn-replan-hook");
      if (replanBtn) replanBtn.addEventListener("click", () => {
        showStep("repo");
        $("plan-card").scrollIntoView({ block: "start" });
        toast("重新检查时保持勾选，再点下方主按钮即可安装钩子");
      });
    }
    const view = guardResultView(latest, commandChecks);
    keysGrid($("guard-facts"), [
      ["守卫编译", compiled ? "已编译" : "未编译"],
      ["提交钩子", hook.installed === true ? "已安装" : "未安装 · 仅手动守卫"],
      ["规则材料", guard.rules_path ? "已生成 · 自动加载未实测" : "报告未提供"],
      ["最近结果", view.text],
      ["结果来源", guardSourceLabel(latest.source)],
      ["命令检查", commandChecks === 0 ? "无命令检查" : (latest.commands_ran === true ? "已运行" : "未运行（静态模式）")],
      ["报告时间", latest.generated_at || "—"],
    ]);
    const notes = [];
    if (!compiled) {
      notes.push(guard.error || (guard.initial || {}).reason || "守卫未编译；当前没有提交拦截。");
    } else if (hook.installed !== true) {
      notes.push("钩子未安装，当前只有手动守卫；不要把“仅手动守卫”理解为已保护。");
    }
    if (compiled && commandChecks > 0 && latest.commands_ran !== true) {
      notes.push("命令检查未运行；静态检查未发现问题不代表测试通过。");
    }
    if (view.note) notes.push(view.note);
    if (guard.rules_path) {
      notes.push("规则材料已生成，但 .trae/rules 自动加载尚未实测，不能称为已自动注入。");
    }
    $("guard-note").textContent = notes.join(" ");
    renderGuardFailures(latest);
    renderGuardCommands(guard);
    $("btn-guard-run").disabled = !compiled;
    $("btn-guard-verify").disabled = !compiled || commandChecks === 0;
    $("guard-hint").textContent = !compiled
      ? "守卫未编译；先检查恢复报告里的 guard 错误。"
      : commandChecks === 0
        ? "交接包没有命令检查；检查交接规则只做静态检查。"
        : "检查交接规则只做静态检查；“运行项目验证”会执行交接包里的命令，需要确认。";
  }

  async function runGuard(runCommands) {
    const guard = S.guard || {};
    if (guard.compiled !== true) {
      toast("守卫未编译，不能运行");
      return;
    }
    if (runCommands) {
      try {
        const answer = await api("dialog/confirm", {
          title: "运行项目验证？",
          message: guardConfirmMessage(guard),
        });
        if (!answer.confirmed) {
          toast("已取消运行项目验证");
          return;
        }
      } catch (error) {
        if (error.code !== "cancelled") toast(error.message);
        return;
      }
    }
    const my = S.epoch;
    try {
      const data = await withBusy(
        runCommands ? "正在运行项目验证（会执行命令）…" : "正在检查交接规则…",
        () => api("guard/run", { run_commands: runCommands, confirm: runCommands }),
      );
      if (my !== S.epoch) return;
      S.guard = data.guard || S.guard;
      renderGuard();
      if (data.status === "timeout") {
        toast("守卫运行超时；没有生成新报告");
      } else if (data.status === "error") {
        toast("守卫运行出错；请查看报告与日志");
      } else if (data.status === "pass") {
        toast("守卫通过；请按结果来源判断是否跑过命令");
      } else {
        toast("守卫未通过；请查看失败检查");
      }
    } catch (error) {
      if (my !== S.epoch) return;
      toast(error.message);
      if (error.detail) console.warn(error.detail);
    }
  }

  async function loadPrompt() {
    try {
      const data = await api("materials/read", { kind: "instructions" });
      $("prompt-text").value = data.text;
      $("prompt-path").textContent = "读取：" + data.path;
    } catch (error) {
      $("prompt-text").value = "无法读取接手指令：" + error.message + (error.detail ? "\n" + error.detail : "");
    }
  }

  async function showMaterial(kind, title) {
    try {
      const data = await api("materials/read", { kind });
      $("material-card").hidden = false;
      $("material-title").textContent = title;
      $("material-path").textContent = data.path;
      $("material-text").textContent = data.text;
      $("material-card").scrollIntoView({ block: "start" });
    } catch (error) {
      toast("材料读取失败：" + error.message);
    }
  }

  // ------------------------------------------------------------------
  // acceptance
  // ------------------------------------------------------------------
  function renderAcceptanceResult(mode, data) {
    const isWorkspace = mode === "workspace";
    const box = $(isWorkspace ? "workspace-check-result" : "first-commit-result");
    const pill = $(isWorkspace ? "workspace-check-pill" : "first-commit-pill");
    box.hidden = false;
    const passed = data.passed === true;
    box.className = "accept-result " + (passed ? "pass" : "fail");
    setPill(pill, passed ? "ok" : "bad", passed ? "通过" : "未通过");
    const record = data.record || {};
    const checks = record.checks || [];
    box.innerHTML = `<div class="head"><h3>${isWorkspace ? "工作区检查" : "首次提交验收"}：${passed ? "PASS" : "FAIL"}</h3>
      <span class="pill ${passed ? "ok" : "bad"}">exit ${esc(String(data.exit_code))}${data.timeout ? " · 超时" : ""}</span></div>
      <div class="sub">${isWorkspace ? "工作区通过不等于首次提交验收通过。" : "首次提交验收会核对单父、父=基线、允许范围和该提交中的冻结文件。"}</div>
      <div class="table-wrap"><table class="table"><thead><tr><th>检查项</th><th>结果</th><th>说明</th></tr></thead><tbody>
      ${checks.map((check) => `<tr><td class="mono">${esc(check.name)}</td><td><span class="pill ${check.result === "pass" ? "ok" : "bad"}">${esc(check.result)}</span></td><td>${esc(check.detail || check.expected || "")}</td></tr>`).join("") || '<tr><td colspan="3">后端未返回逐项结果，请查看输出。</td></tr>'}
      </tbody></table></div>
      <div class="hint" style="margin-top:8px">记录：${esc(data.record_path || "未写入")}${record.head_at_check ? " · head_at_check " + esc(record.head_at_check) : ""}${record.dirty !== undefined ? " · dirty " + esc(String(record.dirty)) : ""}</div>
      <details style="margin-top:8px"><summary>后端输出尾部</summary><pre class="codeblock mono">${esc(data.output_tail || "")}</pre></details>`;
  }

  async function runAcceptance(firstCommit) {
    if (!S.report && !(S.passportAttach && S.passportAttach.workspace)) return;
    const my = S.epoch;
    const commit = $("commit-input").value.trim();
    if (firstCommit && !isSha(commit)) {
      toast("请先填入 40 位首次提交 SHA");
      return;
    }
    try {
      const data = await withBusy(firstCommit ? "运行指定首次提交验收（含独立副本测试）…" : "运行工作区检查…", () =>
        api(firstCommit ? "accept/first-commit" : "accept/workspace", firstCommit ? { commit } : {}));
      if (my !== S.epoch) return;
      S.acceptance[firstCommit ? "first" : "workspace"] = data;
      renderAcceptanceResult(firstCommit ? "first" : "workspace", data);
      if (data.passed) markStep("accept");
      toast((firstCommit ? "首次提交验收" : "工作区检查") + (data.passed ? "通过" : "未通过"));
    } catch (error) {
      if (my !== S.epoch) return;
      toast("验收未执行：" + error.message);
    }
  }

  // ------------------------------------------------------------------
  // A: preview and export
  // ------------------------------------------------------------------
  function renderPreview(data) {
    const preview = data.preview;
    $("preview-card").hidden = false;
    hideError($("send-error"));
    setPill($("preview-pill"), "info", "已生成 · 待确认");
    keysGrid($("preview-facts"), [
      ["项目", preview.project.display_name],
      ["handoff_id", preview.handoff_id],
      ["基线", preview.baseline.short_sha + " · " + preview.baseline.sha],
      ["仓库", preview.repository.toplevel],
      ["HEAD / 分支", preview.repository.head + " / " + preview.repository.branch],
      ["快照指纹", preview.snapshot.fingerprint],
      ["预览文件", data.preview_path],
      ["生成时间", preview.generated_at],
    ]);
    $("preview-stats").innerHTML = [
      ["暂存", preview.staged.files.length, "个文件"],
      ["未暂存", preview.unstaged.files.length, "个文件"],
      ["选中新文件", preview.selected_files.length, "按原始字节"],
      ["留在本机", preview.excluded_files.length, "不进入包"],
    ].map(([key, value, detail]) => `<div class="stat"><div class="k">${esc(key)}</div><div class="v">${esc(String(value))}</div><div class="d">${esc(detail)}</div></div>`).join("");
    chips($("preview-staged"), preview.staged.files.map((row) => row.path));
    chips($("preview-unstaged"), preview.unstaged.files.map((row) => row.path));
    chips($("preview-selected"), preview.selected_files.map((row) => row.path));
    chips($("preview-excluded"), preview.excluded_files.map((row) => row.path + "（" + (row.reason || "未选中") + "）"));
    const risks = preview.risks || [];
    $("preview-risks").hidden = !risks.length;
    $("preview-risks").innerHTML = risks.map(esc).join("<br>");
    S.preview = preview;
    S.previewId = data.preview_id;
    $("btn-export").disabled = false;
    $("preview-hint").textContent = "确认导出时会重新计算并比对指纹。";
    $("preview-card").scrollIntoView({ block: "start" });
  }

  async function runPreview() {
    const repo = $("a-repo").value.trim();
    const handoff = $("a-handoff").value.trim();
    if (!repo || !handoff) {
      showError($("send-error"), "请先选择 A 的仓库和 handoff.json。");
      return;
    }
    hideError($("send-error"));
    $("preview-card").hidden = true;
    $("export-card").hidden = true;
    S.preview = null;
    S.previewId = "";
    S.exportInfo = null;
    try {
      const data = await withBusy("重算快照并生成预览…", () => api("send/preview", { repo, handoff }));
      if (data.status !== "preview") {
        showError($("send-error"), "预览没有生成。", data.output_tail || data.stderr || "");
        return;
      }
      renderPreview(data);
      toast("预览已生成；材料指纹已计算");
    } catch (error) {
      showError($("send-error"), error.message, error.detail);
    }
  }

  function renderExport(data) {
    const info = data.info;
    $("export-card").hidden = false;
    setPill($("export-pill"), "ok", "已导出并回读校验");
    keysGrid($("export-facts"), [
      ["文件", info.path],
      ["字节", fmtBytes(info.bytes)],
      ["SHA-256", info.sha256],
      ["快照指纹", info.snapshot_fingerprint],
      ["handoff_id", info.handoff_id],
      ["manifest", info.manifest_digest],
      ["导出时间", info.exported_at],
    ]);
    $("export-next").innerHTML = `导出时先写临时文件，重新验包通过后才替换目标文件。可以把这个包交给 B，在同一个应用的“接手（B）”里打开。`;
    const project = (S.bundle && S.bundle.summary && S.bundle.summary.project) || "这个项目";
    const labels = { claude: "Claude Code", codex: "Codex", cursor: "Cursor", antigravity: "Antigravity", trae: "TRAE", legacy: "会话", paste: "会话" };
    S.giveSentence = `这是我在 ${labels[S.detach.source] || "会话"} 里做到一半的 ${project}，用 AgentTransfer 打开就能接着做。`;
    $("give-sentence").textContent = S.giveSentence;
    S.exportInfo = info;
    S.exportPath = info.path;
    const legacy = $("give-legacy-export");
    if (legacy) legacy.open = true;
    $("export-card").scrollIntoView({ block: "start" });
  }

  async function runExport() {
    if (!S.previewId) {
      showError($("send-error"), "还没有可确认的预览。");
      return;
    }
    hideError($("send-error"));
    try {
      const data = await withBusy("确认导出（重算指纹并回读临时包）…", () => api("send/export", { preview_id: S.previewId }));
      if (data.status === "refused") {
        showError($("send-error"), "导出被拒绝：材料在预览后发生变化或预览已失效。", data.output_tail || "");
        $("preview-hint").textContent = "重新生成预览后再次确认。";
        return;
      }
      renderExport(data);
      toast("已导出：" + data.path);
    } catch (error) {
      if (error.code !== "cancelled") showError($("send-error"), error.message, error.detail);
      else toast("已取消导出");
    }
  }

  async function openExportInB() {
    if (!S.exportPath) return;
    setMode("b");
    await openBundle(S.exportPath);
    showStep("open");
  }

  // ------------------------------------------------------------------
  // record
  // ------------------------------------------------------------------
  const RECORD_FIELDS = ["rec-start", "rec-end", "rec-blocker", "rec-env", "rec-biz", "rec-commit", "rec-tests", "rec-result"];

  function bindRecord() {
    const saved = store.get("at.host.record", {});
    for (const id of RECORD_FIELDS) {
      const node = $(id);
      if (!node) continue;
      if (saved[id] != null) node.value = saved[id];
      node.addEventListener("input", () => {
        const record = {};
        for (const field of RECORD_FIELDS) record[field] = $(field).value;
        store.set("at.host.record", record);
      });
    }
    $("rec-commit").addEventListener("input", () => renderCommands());
    $("commit-input").addEventListener("input", () => {
      const attached = S.passportAttach && S.passportAttach.workspace;
      $("btn-run-first").disabled = !((S.report || attached) && isSha($("commit-input").value.trim()));
      renderCommands();
    });
    $("btn-export-record").addEventListener("click", exportRecord);
  }

  function exportRecord() {
    const record = {};
    for (const id of RECORD_FIELDS) record[id] = $(id).value;
    const paths = actualPaths();
    const report = S.report || {};
    const payload = {
      record_version: "agenttransfer.takeover-record.v1",
      exported_at: new Date().toISOString(),
      host: S.health,
      bundle: S.bundle ? {
        path: S.bundle.summary.path,
        sha256: S.bundle.summary.sha256,
        handoff_id: S.bundle.summary.handoff_id,
        snapshot_fingerprint: S.bundle.summary.snapshot_fingerprint,
      } : null,
      plan: S.plan,
      receive_report: report.result ? {
        result: report.result,
        repeat: report.repeat === true,
        handoff_id: report.handoff_id,
        bundle_sha256: (report.bundle || {}).sha256,
        decision: (report.scene || {}).decision,
        workspace: paths.workspace,
        instruction_file: paths.instruction,
        handoff_md: paths.handoff,
        evidence_md: paths.evidence,
        materials: paths.materials,
        report_path: paths.report,
        progress: report.progress || null,
        b_original_unchanged: (report.scene || {}).b_original_unchanged,
      } : null,
      acceptance: { workspace: S.acceptance.workspace, first_commit: S.acceptance.first },
      record,
      limits: [
        "页面不执行导入内容里的命令；所有节点都由固定本地接口完成。",
        "同机结果不能替代异机真人实测。",
        "工作区检查与首次提交验收是两项独立结论。",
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
  // health and boot
  // ------------------------------------------------------------------
  async function restoreSession(data) {
    if (!data.bundle || !data.bundle.path) return;
    await openBundle(data.bundle.path);
    if (!data.report || !data.report.path) return;
    try {
      const state = await api("receive/state", {});
      if (!S.bundle || state.report.handoff_id !== S.bundle.summary.handoff_id) return;
      S.report = state.report;
      S.reportPath = state.report_path || "";
      S.workspace = state.workspace || ((state.report.next || {}).open_directory || "");
      S.guard = state.guard || null;
      await renderContinue();
      markStep("card");
      markStep("repo");
      if (S.mode !== "home") showStep("continue");
      toast("已恢复上次的接收状态，继续使用实际工作区");
    } catch (_) {
      /* no persisted report: the user can preflight again */
    }
  }

  async function loadHealth() {
    try {
      const data = await api("health", null, "GET");
      S.health = data;
      $("offline").hidden = true;
      setPill($("backend-state"), "ok", "后端已连接");
      $("foot-backend").textContent = data.frozen
        ? "本地后端已连接 · 单文件应用"
        : "后端 " + data.host_version + " · Python " + data.python + " · " + (data.trae && data.trae.exe ? "TRAE 已找到" : "TRAE 未找到");
      if (data.demo_available === false) {
        $("btn-demo").hidden = true;
        $("demo-error").hidden = false;
        $("demo-error").innerHTML = "<b>示例缺失。</b>请重新安装应用，或直接选择上方交接包。";
      }
      $("app-version").textContent = data.app_version || "0.5.0";
      $("rail-runtime").textContent = "runtime " + data.runtime;
      loadDetachJobs();
      if (
        (detachSource() === "claude" && !S.detach.env.claude) ||
        (detachSource() === "trae" && !S.detach.env.trae)
      ) {
        refreshDetachEnv(detachSource());
      }
      if (data.bundle && data.bundle.path) {
        $("rail-sha").textContent = "SHA-256 " + String(data.bundle.sha256 || "").slice(0, 16) + "…";
      }
      if (!data.trae || !data.trae.exe) {
        $("btn-open-trae").title = "没有找到 TRAE CN；可以用“打开工作区目录”作为备用。";
      }
      updateStatus();
      if (data.passport && data.passport.path) {
        restorePassport().catch((error) => console.warn("passport restore failed", error));
      } else if (data.bundle && data.bundle.path) {
        restoreSession(data).catch((error) => console.warn("restore failed", error));
      }
    } catch (error) {
      S.health = null;
      $("offline").hidden = false;
      $("host-banner").hidden = true;
      setPill($("backend-state"), "bad", "后端未连接");
      setPill($("status-pill"), "bad", "无法操作");
      $("foot-backend").textContent = "后端未连接：" + error.message;
      document.querySelectorAll("button").forEach((button) => {
        if (button.id !== "btn-exit") button.disabled = true;
      });
    }
  }

  async function exitApp() {
    try {
      await api("exit", {});
      toast("宿主正在关闭，可以关闭本窗口");
    } catch (_) {
      window.close();
    }
  }

  function mergeContinueCards() {
    const body = $("continue-body");
    if (!body || $("continue-main")) return;
    const locationCard = $("continue-facts").closest(".card");
    const progressCard = $("progress-facts").closest(".card");
    const commandCard = $("command-list").closest(".card");
    if (!locationCard || !progressCard || !commandCard) return;
    const main = document.createElement("div");
    main.className = "card continue-main";
    main.id = "continue-main";
    [locationCard, progressCard, commandCard].forEach((card) => {
      card.classList.remove("card");
      main.appendChild(card);
    });
    const grid = body.querySelector(".grid2");
    body.insertBefore(main, grid || body.firstChild);
    if (grid) grid.remove();
  }

  function ensureHelpPopover() {
    let pop = $("help-popover");
    if (!pop) {
      pop = document.createElement("div");
      pop.id = "help-popover";
      pop.className = "help-popover";
      pop.hidden = true;
      pop.setAttribute("role", "tooltip");
      document.body.appendChild(pop);
    }
    return pop;
  }

  function hideHelpTip(force) {
    if (S.helpPinned && !force) return;
    const pop = $("help-popover");
    if (pop) pop.hidden = true;
    S.activeHelpTip = null;
    S.helpPinned = false;
  }

  function showHelpTip(tip, pin) {
    if (!tip) return;
    const text = tip.dataset.tip || tip.getAttribute("title") || "";
    if (!text) return;
    if (!tip.dataset.tip) {
      tip.dataset.tip = text;
      tip.removeAttribute("title");
    }
    S.activeHelpTip = tip;
    S.helpPinned = !!pin;
    const pop = ensureHelpPopover();
    pop.textContent = text;
    pop.hidden = false;
    pop.style.visibility = "hidden";
    const rect = tip.getBoundingClientRect();
    const popRect = pop.getBoundingClientRect();
    let left = rect.left + rect.width / 2 - popRect.width / 2;
    left = Math.max(12, Math.min(left, window.innerWidth - popRect.width - 12));
    let top = rect.bottom + 8;
    if (top + popRect.height > window.innerHeight - 12) {
      top = Math.max(12, rect.top - popRect.height - 8);
    }
    pop.style.left = Math.round(left) + "px";
    pop.style.top = Math.round(top) + "px";
    pop.style.visibility = "visible";
  }

  function enhanceHelpTips(root) {
    const scope = root || document;
    scope.querySelectorAll(".help-tip").forEach((tip) => {
      if (!tip.dataset.helpReady) {
        tip.dataset.helpReady = "1";
        const title = tip.getAttribute("title");
        if (title) {
          tip.dataset.tip = title;
          tip.removeAttribute("title");
        }
        tip.setAttribute("role", "button");
        tip.setAttribute("tabindex", "0");
        tip.setAttribute("aria-label", "查看说明");
      }
      if (!tip.dataset.tipBound) {
        tip.dataset.tipBound = "1";
        tip.addEventListener("keydown", (event) => {
          if (event.key !== "Enter" && event.key !== " ") return;
          event.preventDefault();
          event.stopPropagation();
          if (S.activeHelpTip === tip && S.helpPinned) hideHelpTip(true);
          else showHelpTip(tip, true);
        });
      }
    });
  }

  function initHelpTips() {
    if (S.helpTipsReady) return;
    S.helpTipsReady = true;
    S.enhanceHelpTips = enhanceHelpTips;
    enhanceHelpTips(document);
    document.addEventListener("mouseover", (event) => {
      const tip = event.target && event.target.closest ? event.target.closest(".help-tip") : null;
      if (tip && tip !== S.activeHelpTip) showHelpTip(tip, false);
    });
    document.addEventListener("mouseout", (event) => {
      const tip = event.target && event.target.closest ? event.target.closest(".help-tip") : null;
      if (tip && tip === S.activeHelpTip && !S.helpPinned) hideHelpTip(false);
    });
    document.addEventListener("click", (event) => {
      const target = event.target;
      const tip = target && target.closest ? target.closest(".help-tip") : null;
      if (tip) {
        event.preventDefault();
        event.stopPropagation();
        if (S.activeHelpTip === tip && S.helpPinned) hideHelpTip(true);
        else showHelpTip(tip, true);
        return;
      }
      if (target && target.closest && target.closest("#help-popover")) return;
      if (S.activeHelpTip || S.helpPinned) hideHelpTip(true);
    });
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && S.activeHelpTip) hideHelpTip(true);
    });
    window.addEventListener("scroll", () => {
      if (S.activeHelpTip) hideHelpTip(true);
    }, true);
    window.addEventListener("resize", () => {
      if (S.activeHelpTip) hideHelpTip(true);
    });
  }

  function bind() {
    document.body.classList.add("simple");
    mergeContinueCards();
    const giveSource = $("give-source");
    if (giveSource && $("detach-card").parentElement !== giveSource) {
      giveSource.appendChild($("detach-card"));
    }
    $("btn-home-top").addEventListener("click", showHome);
    const historyLink = $("rail-history-link");
    if (historyLink) {
      historyLink.addEventListener("click", (event) => {
        event.preventDefault();
        showHistory();
      });
    }
    const homeHistoryLink = $("link-home-history");
    if (homeHistoryLink) {
      homeHistoryLink.addEventListener("click", (event) => {
        event.preventDefault();
        showHistory();
      });
    }
    [["rail-sessions-link", "sessions"], ["rail-memory-link", "memory"], ["rail-settings-link", "settings"]].forEach(([id, page]) => {
      const link = $(id);
      if (link) {
        link.addEventListener("click", (event) => {
          event.preventDefault();
          openConsolePage(page);
        });
      }
    });
    [["link-give-switch", "give", "switch-card"], ["link-give-portable", "give", "portable-create-card"], ["link-receive-portable", "receive", "portable-import-section"]].forEach(([id, page, anchor]) => {
      const link = $(id);
      if (link) {
        link.addEventListener("click", (event) => {
          event.preventDefault();
          openConsolePage(page, { anchor });
        });
      }
    });
    if ($("btn-copy-sentence")) {
      $("btn-copy-sentence").addEventListener("click", () => copyText(S.giveSentence, "给对方的一句话"));
    }
    $("mode-tabs").querySelectorAll("button[data-mode]").forEach((button) => {
      button.addEventListener("click", () => setMode(button.dataset.mode));
    });
    $("btn-home").addEventListener("click", showHome);
    $("btn-choose-give").addEventListener("click", () => startGive("claude"));
    $("btn-choose-receive").addEventListener("click", () => {
      setMode("b");
      showStep("open");
    });
    $("btn-advanced-a").addEventListener("click", () => {
      document.body.classList.remove("simple");
      setMode("a");
    });
    $("btn-demo").addEventListener("click", runDemo);
    $("btn-pick-passport").addEventListener("click", () => openPassport());
    $("btn-passport-refresh").addEventListener("click", refreshPassport);
    $("passport-target").addEventListener("change", togglePassportTarget);
    const armHooks = $("passport-arm-hooks");
    if (armHooks) armHooks.addEventListener("change", togglePassportTarget);
    ["passport-repo", "passport-out", "passport-root"].forEach((id) => {
      const input = $(id);
      if (input) input.addEventListener("input", togglePassportTarget);
    });
    $("btn-pick-passport-out").addEventListener("click", () => pickDirectory("passport_out", "passport-out"));
    $("btn-pick-passport-repo").addEventListener("click", () => pickDirectory("repo", "passport-repo"));
    $("btn-pick-passport-root").addEventListener("click", () => pickDirectory("workspace_root", "passport-root"));
    $("btn-passport-attach").addEventListener("click", runPassportAttach);
    const passportBack = $("btn-passport-back");
    if (passportBack) {
      passportBack.addEventListener("click", () => {
        S.passportFlowStep = "import";
        updatePassportFlowView();
        document.querySelector(".main").scrollTop = 0;
      });
    }
    const passportResume = $("btn-passport-resume");
    if (passportResume) {
      passportResume.addEventListener("click", () => {
        if (!S.passportInspect) return;
        S.passportFlowStep = "config";
        updatePassportFlowView();
        document.querySelector(".main").scrollTop = 0;
      });
    }
    document.querySelectorAll("#passport-target-cards .target-card").forEach((card) => {
      card.addEventListener("click", () => {
        const select = $("passport-target");
        if (!select || select.value === card.dataset.target) return;
        select.value = card.dataset.target;
        togglePassportTarget();
        const previewBox = $("passport-context-preview-result");
        S.passportContextPreview = null;
        S.passportContextPreviewKey = "";
        if (previewBox && !previewBox.hidden) {
          previewBox.innerHTML = '<span class="hint">目标已变更，请重新预览新会话加载内容。</span>';
        }
      });
    });
    const detachOutInput = $("detach-out");
    if (detachOutInput) detachOutInput.addEventListener("input", syncGiveSaveSummary);
    const detailDrawer = $("passport-detail-drawer");
    const historyDrawer = $("passport-history-drawer");
    const bindDrawer = (drawer, openId, closeIds) => {
      const opener = $(openId);
      if (drawer && opener) opener.addEventListener("click", () => { drawer.hidden = false; });
      (closeIds || []).forEach((id) => {
        const button = $(id);
        if (drawer && button) button.addEventListener("click", () => { drawer.hidden = true; });
      });
      if (drawer) {
        drawer.addEventListener("click", (event) => {
          if (event.target === drawer) drawer.hidden = true;
        });
      }
    };
    bindDrawer(detailDrawer, "btn-open-passport-detail", ["btn-close-passport-detail", "btn-close-passport-detail-x"]);
    bindDrawer(historyDrawer, "btn-open-passport-history", ["btn-close-passport-history-x"]);
    document.addEventListener("keydown", (event) => {
      if (event.key !== "Escape") return;
      [detailDrawer, historyDrawer].forEach((drawer) => {
        if (drawer && !drawer.hidden) drawer.hidden = true;
      });
    });
    const invalidateContextPreview = () => {
      S.passportContextPreview = null;
      S.passportContextPreviewKey = "";
      const box = $("passport-context-preview-result");
      if (box && !box.hidden) {
        box.innerHTML = '<span class="hint">输入已变更，请重新预览新会话加载内容。</span>';
      }
    };
    const toggleContextModeFields = () => {
      const mode = ($("passport-context-mode") || {}).value || "basic";
      const modelFields = $("passport-model-fields");
      if (modelFields) modelFields.hidden = mode !== "smart";
      const consentLine = $("passport-smart-consent-line");
      if (consentLine) consentLine.hidden = !(mode === "smart" && S.passportContextDisclosure);
      const preset = ($("passport-budget-preset") || {}).value || "8000";
      const custom = $("passport-context-budget");
      if (custom) custom.hidden = preset !== "custom";
      if (mode === "smart") {
        const targetProv = ($("passport-target-provider") || {}).value || "";
        const targetModel = ($("passport-target-model") || {}).value || "";
        const smartProv = $("passport-smart-provider");
        if (smartProv && !smartProv.value && targetProv) {
          smartProv.value = targetProv;
          populateSmartModels(targetProv, targetModel);
        }
        const modelName = $("passport-model-name");
        if (modelName && !modelName.value.trim() && targetModel) modelName.value = targetModel;
        const baseUrl = $("passport-model-base-url");
        if (baseUrl && !baseUrl.value.trim() && targetProv && SMART_PROVIDER_BASE_URLS[targetProv]) {
          baseUrl.value = SMART_PROVIDER_BASE_URLS[targetProv];
          baseUrl.placeholder = SMART_PROVIDER_BASE_URLS[targetProv];
        }
      }
    };
    const contextPreviewButton = $("btn-passport-context-preview");
    if (contextPreviewButton) contextPreviewButton.addEventListener("click", previewPassportContext);
    const contextAnalyzeButton = $("btn-passport-context-analyze");
    if (contextAnalyzeButton) contextAnalyzeButton.addEventListener("click", analyzePassportContext);
    const historySearchButton = $("btn-passport-history-search");
    if (historySearchButton) historySearchButton.addEventListener("click", searchPassportHistory);
    const historyQuery = $("passport-history-query");
    if (historyQuery) {
      historyQuery.addEventListener("keydown", (event) => {
        if (event.key === "Enter") searchPassportHistory();
      });
    }
    const openMaterialsButton = $("btn-passport-open-materials");
    if (openMaterialsButton) {
      openMaterialsButton.addEventListener("click", async () => {
        const report = S.passportAttach || {};
        const retrieval = ((report.context_plan || {}).retrieval || {});
        const path = retrieval.history_dir || (report.delivery || {}).materials_dir || report.output || report.workspace;
        if (!path) { toast("尚未生成可打开的材料目录"); return; }
        try {
          await api("unified/open-folder", { path });
        } catch (error) {
          toast("打开材料失败：" + (error.message || ""));
        }
      });
    }
    const historyResults = $("passport-history-results");
    if (historyResults) {
      historyResults.addEventListener("click", (event) => {
        const button = event.target && event.target.closest ? event.target.closest("[data-copy-ref]") : null;
        if (!button) return;
        copyText(button.getAttribute("data-copy-ref") || "", "历史引用");
      });
    }
    const reconnectButton = $("btn-passport-reconnect");
    if (reconnectButton) reconnectButton.addEventListener("click", reconnectPassportContext);
    const fullTitleButton = $("btn-passport-full-title");
    if (fullTitleButton) {
      fullTitleButton.addEventListener("click", () => {
        const sourceTitle = $("passport-source-title");
        const full = (sourceTitle && sourceTitle.dataset.fullTitle) || (sourceTitle && sourceTitle.textContent) || "";
        openPassportTitleModal(full);
      });
    }
    const closeTitleModal = $("btn-close-title-modal");
    if (closeTitleModal) closeTitleModal.addEventListener("click", closePassportTitleModal);
    const titleModal = $("passport-title-modal");
    if (titleModal) {
      titleModal.addEventListener("click", (event) => {
        if (event.target === titleModal) closePassportTitleModal();
      });
    }
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape") closePassportTitleModal();
    });
    const contextModeSelect = $("passport-context-mode");
    if (contextModeSelect) {
      contextModeSelect.addEventListener("change", () => {
        S.passportContextDisclosure = null;
        if (contextModeSelect.value === "smart") {
          const advanced = $("passport-advanced-settings");
          if (advanced) advanced.open = true;
        }
        toggleContextModeFields();
        invalidateContextPreview();
      });
    }
    const budgetPreset = $("passport-budget-preset");
    if (budgetPreset) {
      budgetPreset.addEventListener("change", () => {
        toggleContextModeFields();
        invalidateContextPreview();
      });
    }
    initPassportModelSelects();
    const targetProvider = $("passport-target-provider");
    if (targetProvider) {
      targetProvider.addEventListener("change", () => {
        populatePassportModels(targetProvider.value);
        invalidateContextPreview();
      });
    }
    const targetModel = $("passport-target-model");
    if (targetModel) targetModel.addEventListener("change", invalidateContextPreview);
    const smartProvider = $("passport-smart-provider");
    if (smartProvider) {
      smartProvider.addEventListener("change", () => {
        populateSmartModels(smartProvider.value);
        invalidateContextPreview();
      });
    }
    const smartModel = $("passport-smart-model");
    if (smartModel) {
      smartModel.addEventListener("change", () => {
        const nameInput = $("passport-model-name");
        if (nameInput && smartModel.value) nameInput.value = smartModel.value;
        invalidateContextPreview();
      });
    }
    ["passport-context-budget", "passport-pinned-ids", "passport-excluded-ids", "passport-model-base-url", "passport-model-name", "passport-model-key", "passport-repo", "passport-out", "passport-root", "passport-target"].forEach((id) => {
      const input = $(id);
      if (input) input.addEventListener("input", invalidateContextPreview);
    });
    const consentBox = $("passport-smart-consent");
    if (consentBox) {
      consentBox.addEventListener("change", () => {
        S.passportContextPreview = null;
        S.passportContextPreviewKey = "";
      });
    }
    toggleContextModeFields();
    const openAttachFolder = $("btn-open-attach-folder");
    if (openAttachFolder) {
      openAttachFolder.addEventListener("click", async () => {
        const path = S.attachDestination && S.attachDestination.path;
        if (!path) return;
        try {
          await api("unified/open-folder", { path });
        } catch (error) {
          toast("打开文件夹失败：" + error.message);
        }
      });
    }
    const copyAttachPath = $("btn-copy-attach-path");
    if (copyAttachPath) {
      copyAttachPath.addEventListener("click", () => {
        const path = S.attachDestination && S.attachDestination.pathLabel;
        if (path) copyText(path, "路径");
      });
    }
    const copyCodexId = $("btn-copy-codex-id");
    if (copyCodexId) {
      copyCodexId.addEventListener("click", () => {
        const threadId = S.attachDestination && S.attachDestination.threadId;
        if (threadId) copyText(threadId, "会话编号");
      });
    }
    const copyCodexCmd = $("btn-copy-codex-cmd");
    if (copyCodexCmd) {
      copyCodexCmd.addEventListener("click", () => {
        const command = S.attachDestination && S.attachDestination.codexCommand;
        if (command) copyText(command, "打开命令");
      });
    }
    const openCodexThread = $("btn-open-codex-thread");
    if (openCodexThread) {
      openCodexThread.addEventListener("click", async () => {
        const threadId = S.attachDestination && S.attachDestination.threadId;
        if (!threadId) return;
        try {
          await withBusy("正在唤起 Codex 桌面端…", () =>
            api("unified/open-codex-thread", { thread_id: threadId }));
          toast("已请求 Codex 桌面端打开该线程");
        } catch (error) {
          toast("打开 Codex 桌面端失败：" + error.message);
        }
      });
    }
    const openTraeWorkspace = $("btn-open-trae-workspace");
    if (openTraeWorkspace) {
      openTraeWorkspace.addEventListener("click", async () => {
        const path = S.attachDestination && S.attachDestination.path;
        if (!path) return;
        try {
          await withBusy("正在用 TRAE 打开工作区…", () =>
            api("passport/open-trae", { workspace: path }));
          toast("已请求 TRAE 打开该工作区；若未出现请查看 TRAE 窗口或托盘");
        } catch (error) {
          const detail = error.detail || error.message || "未知错误";
          toast("打开 TRAE 工作区失败：" + detail, true);
        }
      });
    }
    const bindNativeOpen = (id, endpoint, toolName) => {
      const button = $(id);
      if (!button) return;
      button.addEventListener("click", async () => {
        const path = S.attachDestination && S.attachDestination.path;
        if (!path) return;
        try {
          await withBusy(`正在用 ${toolName} 打开工作区…`, () => api(endpoint, { workspace: path }));
          toast(`已请求 ${toolName} 打开该工作区文件夹；仅打开工作区，不会恢复或创建原生聊天会话`);
        } catch (error) {
          const detail = error.detail || error.message || "未知错误";
          toast(`打开 ${toolName} 工作区失败：` + detail, true);
        }
      });
    };
    bindNativeOpen("btn-open-cursor-workspace", "passport/open-cursor", "Cursor");
    bindNativeOpen("btn-open-antigravity-workspace", "passport/open-antigravity", "Antigravity");
    $("btn-passport-mcp-inspect").addEventListener("click", inspectPassportMcp);
    $("btn-passport-mcp-remove").addEventListener("click", removePassportMcp);
    document.querySelectorAll("#b-steps .step").forEach((button) => {
      button.addEventListener("click", () => showStep(button.dataset.step));
    });
    if ($("btn-pick-repo")) $("btn-pick-repo").addEventListener("click", () => pickDirectory("repo", "repo-path"));
    if ($("btn-pick-root")) $("btn-pick-root").addEventListener("click", () => pickDirectory("workspace_root", "root-path"));
    if ($("btn-toggle-root")) $("btn-toggle-root").addEventListener("click", () => {
      $("root-path-wrap").hidden = !$("root-path-wrap").hidden;
      if (!$("root-path-wrap").hidden) $("root-path").focus();
    });
    $("btn-plan").addEventListener("click", runPlan);
    $("btn-replan").addEventListener("click", runPlan);
    $("btn-apply").addEventListener("click", runApply);
    $("btn-continue").addEventListener("click", runContinue);
    $("btn-open-trae").addEventListener("click", async () => {
      const button = $("btn-open-trae");
      if (button.disabled) return;
      button.disabled = true;
      const previous = button.textContent;
      button.textContent = "正在打开…";
      try {
        const data = await withBusy("正在打开 TRAE…", () => api("open/trae", {}));
        button.textContent = "TRAE 已打开";
        toast(data.already_open ? "TRAE 已打开过这个工作区，本次没有重复启动" : "已打开 TRAE 新窗口：" + data.workspace);
      } catch (error) {
        button.disabled = false;
        button.textContent = previous;
        toast(error.message);
        if (error.detail) console.warn(error.detail);
      }
    });
    $("btn-open-workspace").addEventListener("click", async () => {
      try { await api("open/folder", { target: "workspace" }); } catch (error) { toast(error.message); }
    });
    $("btn-open-materials").addEventListener("click", async () => {
      try { await api("open/folder", { target: "materials" }); } catch (error) { toast(error.message); }
    });
    $("btn-copy-workspace").addEventListener("click", () => copyText(actualPaths().workspace, "工作区路径"));
    $("btn-guard-run").addEventListener("click", () => runGuard(false));
    $("btn-guard-verify").addEventListener("click", () => runGuard(true));
    $("btn-copy-prompt").addEventListener("click", () => copyText($("prompt-text").value, "接手指令"));
    $("btn-read-prompt").addEventListener("click", loadPrompt);
    $("btn-view-handoff").addEventListener("click", () => showMaterial("handoff", "接手卡原文"));
    $("btn-view-evidence").addEventListener("click", () => showMaterial("evidence", "证据原文"));
    $("btn-close-material").addEventListener("click", () => { $("material-card").hidden = true; });
    $("btn-run-workspace").addEventListener("click", () => runAcceptance(false));
    $("btn-run-first").addEventListener("click", () => runAcceptance(true));
    $("btn-copy-env-fix").addEventListener("click", () => {
      const env = (S.passportAttach || {}).env || {};
      copyText(String(env.repair_command || ""), "修复命令");
    });
    $("btn-copy-continue-env-fix").addEventListener("click", () => {
      const env = (S.passportAttach || {}).env || {};
      copyText(String(env.repair_command || ""), "修复命令");
    });
    const openTraeGuide = $("btn-open-trae-hooks-guide");
    if (openTraeGuide) openTraeGuide.addEventListener("click", openTraeGuideModal);
    const guideModal = $("trae-guide-modal");
    if (guideModal) {
      $("btn-close-trae-guide").addEventListener("click", closeTraeGuideModal);
      guideModal.addEventListener("click", (event) => {
        if (event.target === guideModal) closeTraeGuideModal();
      });
      $("btn-trae-guide-refresh").addEventListener("click", () => loadTraeGuide(true));
      $("btn-trae-guide-scan").addEventListener("click", scanForTraeGuide);
      $("btn-trae-guide-preview").addEventListener("click", traeGuidePreview);
      $("btn-trae-guide-connect").addEventListener("click", traeGuideConnect);
      $("trae-guide-connected").addEventListener("click", (event) => {
        const target = event.target.closest("[data-trae-guide-disconnect]");
        if (target) traeGuideDisconnect(target.dataset.traeGuideDisconnect);
      });
      document.addEventListener("keydown", (event) => {
        if (event.key === "Escape" && !guideModal.hidden) closeTraeGuideModal();
      });
    }
    $("btn-exit").addEventListener("click", exitApp);
    $("btn-plan").disabled = true;
    bindRepoInputs();
    bindRecord();
    bindDetach();
    updateStepVisibility();
    initHelpTips();
  }

  bind();
  let queryParams = null;
  try { queryParams = new URLSearchParams(window.location.search || ""); } catch (_) { queryParams = null; }
  let embedded = false;
  try { embedded = window.self !== window.top; } catch (_) { embedded = true; }
  if (queryParams && queryParams.get("embedded") === "1") embedded = true;
  if (embedded) document.body.classList.add("embedded");
  const initialMode = String((queryParams && (queryParams.get("mode") || queryParams.get("panel"))) || "").toLowerCase();
  const initialPage = String((queryParams && queryParams.get("page")) || "").toLowerCase();
  const initialView = String((queryParams && queryParams.get("view")) || "").toLowerCase();
  if (initialPage === "history") {
    showHistory();
  } else if (["sessions", "memory", "settings"].includes(initialPage)) {
    openConsolePage(initialPage);
  } else if (initialPage === "advanced") {
    openConsolePage(initialView === "receive" || initialView === "restore" ? "receive" : "give");
  } else if (initialMode === "give" || initialMode === "a") {
    startGive("claude");
  } else if (initialMode === "receive" || initialMode === "b") {
    setMode("b");
    showStep("open");
  } else {
    showHome();
  }
  loadHealth();
  loadSourcesDetect();
})();
