/* AgentTransfer phase 22 desktop console.
 * Talks only to the fixed local API exposed by tools/agenttransfer_host.py.
 * All lists, counts, messages, jobs and errors are rendered from backend data.
 */
(function () {
  "use strict";

  const EMBEDDED_CONSOLE = (() => {
    try {
      return window.self !== window.top || new URLSearchParams(window.location.search || "").get("embedded") === "1";
    } catch (_) {
      return true;
    }
  })();
  if (document.body && EMBEDDED_CONSOLE) document.body.classList.add("embedded-console");

  const TOKEN = (document.querySelector('meta[name="at-token"]') || {}).content || "";
  const $ = (id) => document.getElementById(id);
  const esc = (value) =>
    String(value == null ? "" : value).replace(/[&<>"']/g, (ch) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[ch]));
  const fmtNum = (value) => Number(value || 0).toLocaleString("zh-CN");
  const fmtBytes = (value) => {
    const n = Number(value || 0);
    if (!n) return "—";
    if (n < 1024) return n + " B";
    if (n < 1024 * 1024) return (n / 1024).toFixed(1) + " KB";
    return (n / 1024 / 1024).toFixed(2) + " MB";
  };
  const parseTime = (value) => {
    if (!value) return null;
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? null : date;
  };
  const fmtTime = (value) => {
    if (!value) return "—";
    const date = parseTime(value);
    if (!date) return String(value);
    return date.toLocaleString("zh-CN", { hour12: false });
  };
  const timeAgo = (value) => {
    if (!value) return "—";
    const date = parseTime(value);
    if (!date) return String(value);
    const diff = Date.now() - date.getTime();
    if (diff < 0) return fmtTime(value);
    if (diff < 60 * 1000) return "刚刚";
    if (diff < 60 * 60 * 1000) return Math.floor(diff / 60000) + " 分钟前";
    if (diff < 24 * 60 * 60 * 1000) return Math.floor(diff / 3600000) + " 小时前";
    if (diff < 7 * 24 * 60 * 60 * 1000) return Math.floor(diff / 86400000) + " 天前";
    return date.toLocaleDateString("zh-CN");
  };
  const shortSha = (value, size) => String(value || "").slice(0, size || 12);
  const splitLines = (value) =>
    String(value || "").split(/\r?\n/).map((item) => item.trim()).filter(Boolean);

  const PAGE_META = {
    home: { crumb: "工作台", sub: "统一会话 · 项目 · 迁移" },
    give: { crumb: "交出项目", sub: "本机换个 AI 继续 · 发送到另一台设备" },
    receive: { crumb: "接手项目", sub: "导入便携包文件 · 原有接手流程" },
    migration: { crumb: "交出项目", sub: "本机换个 AI 继续 · 发送到另一台设备" },
    projects: { crumb: "会话中心 · 按项目查看", sub: "项目身份与关联会话" },
    sessions: { crumb: "会话中心", sub: "跨来源会话 · 全文搜索 · 多选导出" },
    memory: { crumb: "开发记忆", sub: "需求状态 · 决策时间线 · 冲突 · 原文证据" },
    handoff: { crumb: "会话中心 · 会话导入导出", sub: "导出 / 导入会话上下文包" },
    history: { crumb: "交接记录", sub: "统一记录与原有工作台活动" },
    settings: { crumb: "设置", sub: "工具连接 · 采集范围 · 本地记录" },
  };

  const S = {
    page: "home",
    health: null,
    overview: null,
    projects: [],
    projectQuery: "",
    projectSource: "",
    selectedProjectId: "",
    projectDetail: null,
    sessions: [],
    sessionFilters: { source: "", project_id: "" },
    sessionFilterData: { sources: [], projects: [] },
    sessionQuery: "",
    sessionHits: [],
    sessionSearchLoading: false,
    sessionSearchError: "",
    sessionSearchEpoch: 0,
    searchTimer: null,
    selected: new Set(),
    selectionInfo: new Map(),
    activeSessionId: "",
    sessionDetail: null,
    includeTools: false,
    highlightMessageId: "",
    jobs: [],
    seenJobs: new Set(),
    jobStatusMap: new Map(),
    jobTimer: null,
    exporting: false,
    exportIds: [],
    sourcesLive: {},
    settingsMessage: "",
    guide: null,
    guideBusy: false,
    legacyLoaded: false,
    sessionView: "sessions",
    migrationView: "give",
    importPanelOpen: false,
    historyView: null,
    historyLoaded: false,
    fileAssocLoaded: false,
    historyTransfers: [],
    historyActivity: [],
    historyActivityPath: "",
    historyLoading: false,
    memory: null,
    memoryProjectId: "",
    memoryProjectInitialized: false,
    memoryFilters: { status: "", kind: "", query: "" },
    memoryExtracting: false,
    memoryContext: null,
    memoryContextLoading: false,
    switchOptions: null,
    switchOptionsLoading: false,
    switchProjectId: "",
    switchSource: "",
    switchTarget: "",
    switchSelected: new Set(),
    switchContextMode: "standard",
    switchMaxTokens: "",
    switchExecuteNative: true,
    switchArmHooks: false,
    switchPreview: null,
    switchPreviewLoading: false,
    switchRunning: false,
    switchResult: null,
    switchError: "",
    portableOptions: null,
    portableOptionsLoading: false,
    portableProjectId: "",
    portableSource: "",
    portableSelected: new Set(),
    portableScope: "context",
    portableContextMode: "standard",
    portableMaxTokens: "",
    portablePreview: null,
    portablePreviewLoading: false,
    portableCreating: false,
    portableResult: null,
    portableInspect: null,
    portablePackagePath: "",
    portableUploading: false,
    portableRestoring: false,
    portableRestoreResult: null,
    portableAssoc: null,
    portableInitialChecked: false,
    reliability: null,
    reliabilityLoading: false,
    reliabilityResult: null,
    memoryEdit: null,
    lastMemoryReport: null,
  };

  const FRIENDLY_ERRORS = {
    source_unavailable: "暂时无法读取该来源的会话，请检查连接状态。",
    missing_stop_event: "这轮对话缺少 AI 的最终回复，已保留可用内容。",
    project_mismatch: "所选项目与交接包不匹配，请重新选择项目。",
    project_unknown: "无法确认交接材料的项目归属，请确认后再继续。",
    budget_exceeded: "必须保留的内容超过长度限制，请调整加载范围。",
    mcp_unavailable: "AI 暂时无法自动查询历史记录，请检查历史检索连接（MCP）。",
    mcp_error: "AI 暂时无法自动查询历史记录，请检查历史检索连接（MCP）。",
    lock_stale: "上一次交接任务可能未正常结束，请确认后重新生成。",
    detach_locked: "同一会话正在生成另一个交接包，请等待当前任务完成。",
    output_not_empty: "保存位置已有其他文件，请换一个新的空文件夹。",
    bad_output: "保存位置不可用，请换一个新的空文件夹。",
    repo_mismatch: "所选代码项目与会话记录不匹配，请重新选择项目。",
    lock_unwritable: "无法记录任务状态，请检查目录权限或磁盘空间。",
    zstd_backend_unavailable: "无法完整读取压缩的会话记录，请安装或指定 zstd 解压组件。",
  };

  function friendlyErrorText(error) {
    const code = (error && error.code) || "";
    if (FRIENDLY_ERRORS[code]) return FRIENDLY_ERRORS[code];
    return (error && (error.rawMessage || error.message)) || "操作未完成";
  }

  class ApiError extends Error {
    constructor(message, info) {
      const code = (info || {}).code || "error";
      const raw = message || "后端请求失败";
      super(FRIENDLY_ERRORS[code] || raw);
      this.code = code;
      this.rawMessage = raw;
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

  function toast(message, bad) {
    const node = $("toast");
    if (!node) return;
    node.textContent = String(message || "");
    node.classList.toggle("bad", !!bad);
    node.classList.add("show");
    clearTimeout(toast.timer);
    toast.timer = setTimeout(() => node.classList.remove("show"), 2600);
  }

  async function copyText(text, label) {
    const value = String(text == null ? "" : text);
    if (!value) {
      toast("没有可复制的内容", true);
      return;
    }
    try {
      await navigator.clipboard.writeText(value);
    } catch (_) {
      const box = document.createElement("textarea");
      box.value = value;
      box.style.position = "fixed";
      box.style.opacity = "0";
      document.body.appendChild(box);
      box.select();
      try { document.execCommand("copy"); } catch (_e) { /* ignore */ }
      box.remove();
    }
    toast((label || "内容") + "已复制");
  }

  function sourceLabel(source) {
    if (S.overview) {
      const known = (S.overview.sources || []).find((item) => item.id === source);
      if (known) return known.label || source;
      const extra = (S.overview.extra_sources || []).find((item) => item.id === source);
      if (extra) return extra.label || source;
    }
    return { codex: "Codex", claude: "Claude Code", cursor: "Cursor", antigravity: "Antigravity", trae: "TRAE", imported: "导入的会话" }[source] || source || "未知";
  }

  function sourceBadge(source, label) {
    const text = label || sourceLabel(source);
    const cls = ["codex", "claude", "cursor", "antigravity", "trae", "imported"].includes(source) ? source : "";
    return '<span class="source-badge ' + cls + '">' + esc(text) + "</span>";
  }

  function sourceStateClass(state) {
    return ({
      recording: "ok",
      ready: "info",
      configured_unverified: "info",
      paused: "warn",
      disabled: "neutral",
      empty: "warn",
      incomplete: "warn",
      not_connected: "bad",
      unavailable: "warn",
      error: "bad",
      unknown: "neutral",
    }[state] || "neutral");
  }

  function jobStatusMeta(status) {
    return ({
      queued: { label: "排队中", cls: "neutral" },
      running: { label: "进行中", cls: "info" },
      succeeded: { label: "已完成", cls: "ok" },
      failed: { label: "失败", cls: "bad" },
      cancelled: { label: "已取消", cls: "warn" },
    }[status] || { label: status || "未知", cls: "neutral" });
  }

  function isActiveJob(job) {
    return job && (job.status === "queued" || job.status === "running");
  }

  // ------------------------------------------------------------------
  // Health + overview
  // ------------------------------------------------------------------
  async function loadHealth() {
    const pill = $("backend-state");
    try {
      const health = await api("health", null, "GET");
      S.health = health;
      pill.className = "pill ok";
      pill.textContent = "本地后端已连接";
      if (health && (health.product_version || health.app_version)) {
        $("app-version").textContent = health.product_version || health.app_version;
      }
      $("offline-banner").hidden = true;
      return health;
    } catch (err) {
      pill.className = "pill bad";
      pill.textContent = "后端未连接";
      $("offline-banner").hidden = false;
      return null;
    }
  }

  async function loadOverview() {
    try {
      const data = await api("unified/overview", {});
      S.overview = data;
      if ($("side-db-path")) $("side-db-path").textContent = data.db || "—";
      if (S.page === "home" || !S.page) renderHome();
      return data;
    } catch (err) {
      toast("读取工作台概览失败：" + err.message, true);
      return null;
    }
  }

  // ------------------------------------------------------------------
  // First-connection guide (phase 28)
  // ------------------------------------------------------------------
  async function loadGuide(force) {
    if (!force && S.guide) return S.guide;
    try {
      const data = await api("unified/trae-connect-guide", {});
      S.guide = data;
      renderGuide();
      return data;
    } catch (err) {
      const steps = $("guide-steps");
      if (steps) steps.innerHTML = '<div class="empty">读取首次连接引导失败：' + esc(err.message) + "</div>";
      const badge = $("first-connect-badge");
      if (badge) { badge.className = "pill bad"; badge.textContent = "检测失败"; }
      return null;
    }
  }

  function renderGuide() {
    const g = S.guide;
    if (!g) return;
    const badge = $("first-connect-badge");
    const completed = (g.steps || []).filter((s) => s.status === "ok" || s.status === "verified").length;
    if (badge) {
      badge.className = "pill " + (completed >= 3 ? "ok" : "warn");
      badge.textContent = "已完成 " + completed + " / " + (g.steps || []).length + " 步";
    }
    const steps = $("guide-steps");
    if (steps) {
      steps.innerHTML = (g.steps || []).map((step, index) => {
        const cls = ["ok", "verified"].includes(step.status) ? "ok"
          : ["missing", "need_project"].includes(step.status) ? "warn" : "neutral";
        return '<div class="guide-step"><span class="guide-index">' + (index + 1) + "</span>" +
          '<div class="guide-step-main"><div class="guide-step-title">' + esc(step.label) +
          ' <span class="pill ' + cls + '">' + esc(step.status) + "</span></div>" +
          '<div class="guide-step-detail">' + esc(step.detail || "") + "</div></div></div>";
      }).join("");
    }
    const select = $("guide-project-select");
    if (select) {
      const prev = select.value;
      const projects = g.projects || [];
      if (!projects.length) {
        select.innerHTML = '<option value="">暂无可接入项目（请先在 TRAE 打开项目后点“刷新检测”）</option>';
        select.disabled = true;
      } else {
        select.disabled = false;
        select.innerHTML = projects.map((p) =>
          '<option value="' + esc(p.id) + '">' +
          (p.origin === "trae_workspace"
            ? esc(p.name || p.root_path) + " · " + esc(p.root_path) + "（来自 TRAE 工作区）"
            : esc(p.name || p.root_path) + (p.managed ? "（已连接）" : "")) +
          "</option>"
        ).join("");
        if (prev && projects.some((p) => p.id === prev)) select.value = prev;
      }
    }
    const connected = $("guide-connected");
    if (connected) {
      const rows = (g.projects || []).filter((p) => p.managed || p.registered_for_uninstall);
      connected.innerHTML = rows.length
        ? '<div class="guide-connected-title">已接入项目</div>' + rows.map((p) =>
            '<div class="row-item"><div class="row-main"><b>' + esc(p.name || p.root_path) +
            '</b><div class="row-meta"><code class="mono">' + esc(p.root_path) + "</code> · " +
            (p.managed ? "已接入（管理条目已存在）" : "待解除") + "</div></div>" +
            '<div class="row-side"><button class="btn ghost small" type="button" data-guide-disconnect="' +
            esc(p.id) + '">断开连接</button></div></div>'
          ).join("")
        : "";
    }
    ["btn-guide-preview", "btn-guide-connect"].forEach((id) => {
      const btn = $(id);
      if (btn) btn.disabled = S.guideBusy || !(g.projects || []).length;
    });
  }

  async function guidePreview() {
    const select = $("guide-project-select");
    const projectId = select ? select.value : "";
    if (!projectId) { toast("请先选择项目", true); return; }
    if (S.guideBusy) return;
    S.guideBusy = true;
    const result = $("guide-result");
    if (result) result.textContent = "正在生成配置预览…";
    try {
      const data = await api("unified/trae-connect-preview", { project_id: projectId });
      renderGuide();
      if (result) {
        result.innerHTML = "<b>预览（未写入）</b>：" +
          (data.would_modify ? "将新增/更新管理条目并备份原配置。" : "现有配置已包含相同条目，无需修改。") +
          '<details class="source-details" style="margin-top:6px"><summary>技术详情</summary>' +
          '目标配置：<code class="mono">' + esc(data.config_path) +
          "</code><br>事件：" + esc((data.events || []).join("、")) +
          '<br>命令：<code class="mono">' + esc(data.command || "") + "</code></details>";
      }
    } catch (err) {
      if (result) result.textContent = "预览失败：" + err.message;
      toast("预览自动采集配置失败：" + err.message, true);
    } finally {
      S.guideBusy = false;
      renderGuide();
    }
  }

  async function guideConnect() {
    const select = $("guide-project-select");
    const projectId = select ? select.value : "";
    if (!projectId) { toast("请先选择项目", true); return; }
    if (S.guideBusy) return;
    S.guideBusy = true;
    const result = $("guide-result");
    if (result) result.textContent = "正在写入所选项目的 TRAE 自动采集配置…";
    try {
      const data = await api("unified/trae-connect", { project_id: projectId, confirm: true });
      if (result) {
        result.innerHTML = "<b>已连接</b>：" + (data.changed ? "已写入管理条目。" : "条目已存在，无需修改。") +
          '<details class="source-details" style="margin-top:6px"><summary>技术详情</summary>' +
          '目标配置：<code class="mono">' + esc(data.config_path) + "</code>" +
          (data.backup ? " · 原配置备份 <code class=\"mono\">" + esc(data.backup) + "</code>" : "") +
          '<br>后续真实事件接收后将自动更新“已接收事件”状态；卸载时会读取卸载清单解除本工具条目。</details>';
      }
      S.guideBusy = false;
      await refreshGuideAfterAction();
      toast("已连接所选项目的 TRAE 自动采集");
    } catch (err) {
      if (result) result.textContent = "连接失败：" + err.message;
      toast("连接 TRAE 自动采集失败：" + err.message, true);
    } finally {
      S.guideBusy = false;
      renderGuide();
    }
  }

  async function guideDisconnect(projectId) {
    if (!projectId || S.guideBusy) return;
    S.guideBusy = true;
    const result = $("guide-result");
    if (result) result.textContent = "正在断开并移除 AgentTransfer 管理条目…";
    try {
      const data = await api("unified/trae-disconnect", { project_id: projectId });
      if (result) {
        result.innerHTML = "<b>已断开连接</b>：移除 " + fmtNum(data.removed) + " 条管理条目。" +
          '<details class="source-details" style="margin-top:6px"><summary>技术详情</summary>已保留用户原有配置；配置文件 <code class="mono">' +
          esc(data.config_path) + "</code></details>";
      }
      await refreshGuideAfterAction();
      toast("已断开所选项目的 TRAE 自动采集");
    } catch (err) {
      if (result) result.textContent = "断开失败：" + err.message;
      toast("断开 TRAE 自动采集失败：" + err.message, true);
    } finally {
      S.guideBusy = false;
      renderGuide();
    }
  }

  async function refreshGuideAfterAction() {
    const data = await loadGuide(true);
    await loadOverview();
    if (S.page === "settings" && S.overview) renderSettings();
    return data;
  }

  // ------------------------------------------------------------------
  // Navigation
  // ------------------------------------------------------------------
  function syncSessionView() {
    const projectView = S.sessionView === "projects";
    document.querySelectorAll("#session-view-tabs .view-tab").forEach((btn) => {
      btn.classList.toggle("on", btn.dataset.sessionView === S.sessionView);
    });
    const sessionOnly = [
      document.querySelector("#page-sessions .session-toolbar"),
      $("search-results-panel"),
      document.querySelector("#page-sessions .session-split"),
      $("session-package-panel"),
    ];
    sessionOnly.forEach((node) => { if (node) node.hidden = projectView; });
    const projectViewNode = $("page-projects");
    if (projectViewNode) projectViewNode.hidden = !projectView;
  }

  function syncMigrationView(view) {
    S.migrationView = view === "receive" ? "receive" : "give";
    const give = $("migration-give-view");
    const receive = $("migration-receive-view");
    if (give) give.hidden = S.migrationView !== "give";
    if (receive) receive.hidden = S.migrationView !== "receive";
  }

  function showPage(page) {
    if (page === "migration") page = S.migrationView === "receive" ? "receive" : "give";
    if (page === "memory" || page === "settings") page = "home";
    if (!PAGE_META[page]) page = "home";
    S.page = page;
    document.querySelectorAll("#side-nav .nav-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.page === page);
    });
    document.querySelectorAll("#page-scroll .page").forEach((section) => {
      let active = section.dataset.page === page;
      if (page === "give" || page === "receive") active = section.id === "page-migration";
      section.classList.toggle("active", active);
    });
    const meta = PAGE_META[page] || PAGE_META.home;
    $("crumb-page").textContent = meta.crumb;
    $("topbar-sub").textContent = meta.sub;
    document.title = "AgentTransfer · " + meta.crumb;
    if (page === "sessions") syncSessionView();
    if (page === "give" || page === "receive") syncMigrationView(page);
    $("page-scroll").scrollTop = 0;
  }

  function setImportPanel(open, path) {
    S.importPanelOpen = !!open;
    const panel = $("session-import-panel");
    const toggle = $("btn-session-import-toggle");
    if (panel) panel.hidden = !S.importPanelOpen;
    if (toggle) toggle.textContent = S.importPanelOpen ? "收起导入会话包" : "展开导入会话包";
    if (path && $("import-path")) {
      $("import-path").value = path;
      if (S.importPanelOpen) $("import-path").focus();
    }
  }

  function ensureFileAssocLoaded(force) {
    if (S.fileAssocLoaded && !force) return;
    S.fileAssocLoaded = true;
    api("unified/portable-file-association", { action: "status" }).then((data) => {
      renderPortableAssoc(data);
    }).catch(() => {
      const node = $("portable-assoc-status");
      if (node) node.textContent = "读取 .agentpassport 文件关联状态失败。";
    });
  }

  async function navigate(page, options) {
    options = options || {};
    let mapped = page;
    if (mapped === "projects") {
      S.sessionView = "projects";
      if (options.projectId) S.selectedProjectId = options.projectId;
      if (options.project_query !== undefined) S.projectQuery = String(options.project_query || "").trim();
      mapped = "sessions";
    } else if (mapped === "sessions") {
      S.sessionView = options.sessionView === "projects" ? "projects" : "sessions";
    } else if (mapped === "handoff") {
      S.sessionView = "sessions";
      S.importPanelOpen = true;
      mapped = "sessions";
    } else if (mapped === "migration") {
      S.migrationView = (options.view === "receive" || options.view === "restore") ? "receive" : "give";
      mapped = S.migrationView;
    } else if (mapped === "give" || mapped === "receive") {
      S.migrationView = mapped;
    }
    if (options.source !== undefined) S.sessionFilters.source = options.source || "";
    if (options.project_id !== undefined) S.sessionFilters.project_id = options.project_id || "";
    if (options.query !== undefined) S.sessionQuery = String(options.query || "").trim();
    if (options.projectId) S.selectedProjectId = options.projectId;
    showPage(mapped);
    if (mapped === "home") {
      if (!S.overview) await loadOverview();
      renderHome();
      if (!S.guide) loadGuide(false);
      return;
    }
    if (mapped === "sessions") {
      $("session-search").value = S.sessionQuery;
      await loadSessions();
      syncSessionView();
      if (S.sessionView === "projects") {
        await loadProjects();
        if (S.selectedProjectId && (!S.projectDetail || S.projectDetail.id !== S.selectedProjectId)) {
          await openProjectDetail(S.selectedProjectId);
        }
        return;
      }
      if (options.query !== undefined) {
        if (S.sessionQuery) await runSessionSearch();
        else { renderSearchResults(); renderSessions(); }
      }
      if (options.sessionId) await openSession(options.sessionId, options.highlightMessageId || "");
      else if (S.sessionQuery) await runSessionSearch();
      if (S.importPanelOpen || options.importPath || options.import_path) {
        setImportPanel(true, options.importPath || options.import_path || "");
        renderHandoffImportStatus();
      } else {
        setImportPanel(false);
      }
      return;
    }
    if (mapped === "memory") {
      await loadMemory();
      return;
    }
    if (mapped === "give" || mapped === "receive") {
      if (!S.overview) await loadOverview();
      renderMigration();
      ensureLegacyFrame();
      if (options.legacy === "refresh") refreshLegacyFrame();
      return;
    }
    if (page === "handoff") {
      // Kept for safety: old handoff links map to sessions above.
      return;
    }
    if (mapped === "history") {
      await loadHistory();
      return;
    }
    if (mapped === "settings") {
      await loadOverview();
      await loadReliability();
      renderSettings();
      ensureFileAssocLoaded(false);
    }
  }

  // ------------------------------------------------------------------
  // Home page
  // ------------------------------------------------------------------
  function renderHome() {
    const ov = S.overview;
    if (!ov) return;
    const counts = ov.counts || {};
    const activeSources = (ov.sources || []).filter((item) => item.connection_state === "recording").length;
    const totalSources = (ov.sources || []).length || 3;
    $("home-empty").hidden = Number(counts.sessions || 0) > 0;
    $("home-stats").innerHTML = [
      ["项目", fmtNum(counts.projects), "来自真实会话目录与 Git 身份"],
      ["会话", fmtNum(counts.sessions), "Codex · Claude · Cursor · Antigravity · TRAE 统一索引"],
      ["消息", fmtNum(counts.messages), "工具调用 " + fmtNum(counts.tool_calls) + " 次"],
      ["已连接来源", activeSources + " / " + totalSources, "按真实检测与索引结果计数"],
    ].map(([label, value, sub]) => (
      '<div class="stat-card"><div class="stat-label">' + esc(label) +
      '</div><div class="stat-value">' + esc(value) +
      '</div><div class="stat-sub">' + esc(sub) + "</div></div>"
    )).join("");

    const projects = ov.recent_projects || [];
    $("home-projects").innerHTML = projects.length ? projects.map((project) => {
      const badges = (project.sources || []).map((s) => sourceBadge(s)).join(" ");
      return '<div class="row-item">' +
        '<div class="row-main"><div class="row-title"><b>' + esc(project.name) + "</b>" + badges + "</div>" +
        '<div class="row-meta" title="' + esc(project.root_path) + '">' + esc(project.root_path) + " · 会话 " +
        fmtNum(project.session_count) + " · 消息 " + fmtNum(project.message_count) + " · " + esc(timeAgo(project.last_activity_at)) + "</div></div>" +
        '<div class="row-side"><button class="link-btn" type="button" data-project-detail="' + esc(project.id) + '">详情</button>' +
        '<button class="link-btn" type="button" data-open-project-sessions="' + esc(project.id) + '">会话 →</button></div></div>';
    }).join("") : '<div class="empty">暂无项目。扫描本机来源后会显示真实项目。</div>';

    const sessions = ov.recent_sessions || [];
    $("home-sessions").innerHTML = sessions.length ? sessions.map((session) => (
      '<button class="row-item" type="button" data-open-session="' + esc(session.id) + '">' +
      '<div class="row-main"><div class="row-title">' + sourceBadge(session.source) +
      "<b>" + esc(session.title || session.source_session_id || "未命名会话") + "</b></div>" +
      '<div class="row-meta">' + esc(session.project_name || "未关联项目") + " · 消息 " +
      fmtNum(session.message_count) + " · 工具 " + fmtNum(session.tool_call_count) + "</div></div>" +
      '<div class="row-side">' + esc(timeAgo(session.updated_at || session.created_at)) + "</div></button>"
    )).join("") : '<div class="empty">暂无会话。点击“扫描本机来源”开始索引。</div>';

    $("home-sources").innerHTML = (ov.sources || []).map((source) => {
      const cls = sourceStateClass(source.connection_state);
      return '<button class="row-item" type="button" data-goto="settings">' +
        '<span class="status-dot-sm ' + cls + '"></span>' +
        '<div class="row-main"><div class="row-title"><b>' + esc(source.label) + "</b>" +
        '<span class="pill ' + cls + '">' + esc(source.state_label) + "</span></div>" +
        '<div class="row-meta">会话 ' + fmtNum(source.counts.sessions) + " · 消息 " + fmtNum(source.counts.messages) +
        (source.id === "trae" && source.hooks
          ? " · 事件 " + fmtNum(source.hooks.event_count || 0) + " · 自动采集记录" + (source.hooks.db_exists ? "已找到" : "缺失")
          : "") +
        "</div></div>" +
        '<div class="row-side">' + esc(timeAgo(source.last_activity_at || source.last_scan_at)) + "</div></button>";
    }).join("") || '<div class="empty">暂无来源检测记录。</div>';

    const jobs = (ov.recent_jobs || []).slice(0, 5);
    if (jobs.length) {
      $("home-tasks").innerHTML = jobs.map((job) => {
        const meta = jobStatusMeta(job.status);
        return '<button class="row-item" type="button" data-open-task-drawer="1">' +
          '<div class="row-main"><div class="row-title"><b>' + esc(job.label || job.kind) + "</b>" +
          '<span class="pill ' + meta.cls + '">' + esc(job.cancel_requested && isActiveJob(job) ? "正在取消" : meta.label) + "</span></div>" +
          '<div class="row-meta">' + esc(job.message || job.stage || "") + "</div></div>" +
          '<div class="row-side">' + esc(timeAgo(job.created_at)) + "</div></button>";
      }).join("");
    } else if ((ov.recent_transfers || []).length) {
      $("home-tasks").innerHTML = (ov.recent_transfers || []).slice(0, 5).map((item) => {
        const detail = item.detail || {};
        const status = item.status === "success" ? "ok" : item.status === "failed" ? "bad" : "warn";
        return '<button class="row-item" type="button" data-goto="history">' +
          '<div class="row-main"><div class="row-title"><b>' + esc(item.kind_label || item.kind) + "</b>" +
          '<span class="pill ' + status + '">' + esc(item.status) + "</span></div>" +
          '<div class="row-meta">' + esc(detail.out_path || detail.path || item.target || "") + "</div></div>" +
          '<div class="row-side">' + esc(timeAgo(item.created_at)) + "</div></button>";
      }).join("");
    } else {
      $("home-tasks").innerHTML = '<div class="empty">暂无后台任务。扫描、导出或导入后会在这里显示真实进度。</div>';
    }
  }

  // ------------------------------------------------------------------
  // Projects
  // ------------------------------------------------------------------
  async function loadProjects() {
    try {
      const data = await api("unified/projects", {});
      S.projects = data.items || [];
      renderProjects();
    } catch (err) {
      $("project-list").innerHTML = '<div class="warn-line">读取项目失败：' + esc(err.message) + "</div>";
    }
  }

  function updateProjectSourceOptions() {
    const select = $("project-source-filter");
    const sources = [];
    S.projects.forEach((project) => (project.sources || []).forEach((s) => {
      if (!sources.includes(s)) sources.push(s);
    }));
    select.innerHTML = '<option value="">全部来源</option>' + sources.map((s) =>
      '<option value="' + esc(s) + '">' + esc(sourceLabel(s)) + "</option>"
    ).join("");
    select.value = S.projectSource;
  }

  function renderProjects() {
    if (!$("project-list")) return;
    updateProjectSourceOptions();
    const query = S.projectQuery.trim().toLowerCase();
    const items = S.projects.filter((project) => {
      if (S.projectSource && !(project.sources || []).includes(S.projectSource)) return false;
      if (!query) return true;
      return [project.name, project.root_path, project.git_root, project.git_origin_url, project.identity_kind]
        .some((value) => String(value || "").toLowerCase().includes(query));
    });
    $("project-count").textContent = items.length + " / " + S.projects.length + " 个项目";
    if (!items.length) {
      $("project-list").innerHTML = '<div class="empty">' +
        (S.projects.length ? "没有符合筛选条件的项目。" : "暂无项目。请先扫描本机来源。") + "</div>";
      return;
    }
    $("project-list").innerHTML = items.map((project) => {
      const badges = (project.sources || []).map((s) => sourceBadge(s)).join(" ");
      const counts = (project.session_counts_by_source || {});
      const countText = Object.keys(counts).map((s) => sourceLabel(s) + " " + counts[s]).join(" · ");
      return '<button class="project-card' + (project.id === S.selectedProjectId ? " active" : "") +
        '" type="button" data-project-open="' + esc(project.id) + '">' +
        '<div class="project-card-top"><b>' + esc(project.name) + "</b><span>" + badges + "</span></div>" +
        '<div class="project-path">' + esc(project.root_path) + "</div>" +
        '<div class="project-meta"><span>会话 ' + fmtNum(project.session_count) + "</span><span>消息 " +
        fmtNum(project.message_count) + "</span>" + (countText ? "<span>" + esc(countText) + "</span>" : "") +
        "<span>" + esc(timeAgo(project.last_activity_at)) + "</span></div></button>";
    }).join("");
  }

  async function openProjectDetail(projectId) {
    S.selectedProjectId = projectId;
    renderProjects();
    const pane = $("project-detail");
    pane.innerHTML = '<div class="empty">正在读取项目详情…</div>';
    try {
      const data = await api("unified/project", { project_id: projectId });
      if (S.selectedProjectId !== projectId) return;
      S.projectDetail = data;
      renderProjectDetail();
    } catch (err) {
      pane.innerHTML = '<div class="warn-line">读取项目详情失败：' + esc(err.message) + "</div>";
    }
  }

  function renderProjectDetail() {
    const pane = $("project-detail");
    const data = S.projectDetail;
    if (!data || !data.project) {
      pane.innerHTML = '<div class="empty">选择左侧项目查看详情与关联会话。</div>';
      return;
    }
    const project = data.project;
    const kindLabel = project.identity_kind === "git" ? "Git 仓库" : "目录";
    const roots = (project.roots || []).map((root) => (
      '<div class="root-line"><span class="pill ' + (root.is_git_root ? "ok" : "neutral") + '">' +
      (root.is_git_root ? "Git 根" : (root.is_observed ? "观察路径" : "子目录")) + "</span>" +
      "<code>" + esc(root.root_path) + "</code></div>"
    )).join("") || '<div class="hint">没有记录到项目根路径。</div>';
    const sessions = data.sessions || [];
    const sessionRows = sessions.length ? sessions.map((session) => (
      '<button class="mini-session" type="button" data-open-session="' + esc(session.id) + '">' +
      '<div class="ms-main"><b>' + esc(session.title || session.source_session_id || "未命名会话") + "</b>" +
      "<small>" + esc(sourceLabel(session.source)) + " · 消息 " + fmtNum(session.message_count) +
      " · 工具 " + fmtNum(session.tool_call_count) + " · " + esc(timeAgo(session.updated_at || session.created_at)) +
      "</small></div>" + sourceBadge(session.source) + "</button>"
    )).join("") : '<div class="empty">该项目暂无关联会话。</div>';

    pane.innerHTML =
      '<div class="detail-title"><div><div class="eyebrow">项目详情</div><h2>' + esc(project.name) + "</h2>" +
      '<div class="detail-badges"><span class="pill neutral">' + esc(kindLabel) + "</span>" +
      (project.sources || []).map((s) => sourceBadge(s)).join(" ") + "</div></div>" +
      '<div class="detail-actions">' +
      '<button class="btn ghost small" type="button" data-copy="' + esc(project.root_path) + '">复制路径</button>' +
      '<button class="btn ghost small" type="button" data-open-folder="' + esc(project.root_path) + '">打开目录</button>' +
      '<button class="btn primary small" type="button" data-open-project-sessions="' + esc(project.id) + '">在会话中心筛选</button>' +
      "</div></div>" +
      '<div class="detail-path">' + esc(project.root_path) + "</div>" +
      '<div class="facts-grid">' +
      '<div class="fact"><span>会话</span><b>' + fmtNum(project.session_count) + "</b></div>" +
      '<div class="fact"><span>消息</span><b>' + fmtNum(project.message_count) + "</b></div>" +
      '<div class="fact"><span>Git 根</span><code>' + esc(project.git_root || "—") + "</code></div>" +
      '<div class="fact"><span>Git origin</span><code>' + esc(project.git_origin_url || "—") + "</code></div>" +
      '<div class="fact"><span>最近活动</span><b>' + esc(fmtTime(project.last_activity_at || project.updated_at)) + "</b></div>" +
      '<div class="fact"><span>项目 ID</span><code>' + esc(project.id) + "</code></div>" +
      "</div>" +
      '<div class="subsection-title">项目根路径与观察路径</div>' + roots +
      '<div class="subsection-title">关联会话（' + fmtNum(sessions.length) + "）</div>" +
      '<div class="list-stack">' + sessionRows + "</div>";
  }

  // ------------------------------------------------------------------
  // Sessions + full-text search
  // ------------------------------------------------------------------
  function updateSessionFilterOptions() {
    const data = S.sessionFilterData || { sources: [], projects: [] };
    const sourceSelect = $("session-source-filter");
    sourceSelect.innerHTML = '<option value="">全部来源</option>' + (data.sources || []).map((item) =>
      '<option value="' + esc(item.id) + '">' + esc(item.label) + "</option>"
    ).join("");
    sourceSelect.value = S.sessionFilters.source || "";
    const projectSelect = $("session-project-filter");
    projectSelect.innerHTML = '<option value="">全部项目</option>' +
      '<option value="__unlinked__">未关联项目</option>' +
      (data.projects || []).map((item) =>
        '<option value="' + esc(item.id) + '">' + esc(item.name) + "</option>"
      ).join("");
    projectSelect.value = S.sessionFilters.project_id || "";
  }

  async function loadSessions() {
    try {
      const body = { limit: 2000 };
      if (S.sessionFilters.source) body.source = S.sessionFilters.source;
      if (S.sessionFilters.project_id) body.project_id = S.sessionFilters.project_id;
      const data = await api("unified/sessions", body);
      S.sessions = data.items || [];
      S.sessionFilterData = data.filters || { sources: [], projects: [] };
      updateSessionFilterOptions();
      renderSessions();
      renderSearchResults();
    } catch (err) {
      $("session-list").innerHTML = '<div class="warn-line">读取会话失败：' + esc(err.message) + "</div>";
    }
  }

  function visibleSessions() {
    let items = S.sessions.slice();
    if (S.sessionFilters.source) items = items.filter((s) => s.source === S.sessionFilters.source);
    if (S.sessionFilters.project_id === "__unlinked__") items = items.filter((s) => !s.project_id);
    else if (S.sessionFilters.project_id) items = items.filter((s) => s.project_id === S.sessionFilters.project_id);
    const query = S.sessionQuery.trim().toLowerCase();
    if (query) {
      const hitSessions = new Set((S.sessionHits || []).map((hit) => hit.session_id));
      items = items.filter((session) => {
        if (hitSessions.has(session.id)) return true;
        return [session.title, session.preview, session.cwd, session.source_session_id, session.project_name, session.source_label]
          .some((value) => String(value || "").toLowerCase().includes(query));
      });
    }
    return items;
  }

  function renderSessions() {
    const items = visibleSessions();
    items.forEach((session) => {
      S.selectionInfo.set(session.id, {
        title: session.title || session.source_session_id || "未命名会话",
        source: session.source,
        messages: Number(session.message_count || 0),
      });
    });
    $("session-count").textContent = "显示 " + items.length + " / " + S.sessions.length + " 个会话";
    if (!items.length) {
      $("session-list").innerHTML = '<div class="empty">' +
        (S.sessionQuery || S.sessionFilters.source || S.sessionFilters.project_id
          ? "当前筛选条件下没有会话。可清空筛选或检查全文搜索结果。"
          : "暂无会话。请先扫描本机来源。") + "</div>";
    } else {
      $("session-list").innerHTML = items.map((session) => {
        const checked = S.selected.has(session.id);
        const status = session.capture_status && session.capture_status !== "captured"
          ? '<span class="pill warn">' + esc(session.capture_status === "partial" ? "部分采集" : session.capture_status) + "</span>"
          : "";
        const copy = session.duplicate_turn_possible_regeneration ? "" : "";
        return '<div class="session-row' + (session.id === S.activeSessionId ? " active" : "") + '">' +
          '<input type="checkbox" data-select-session="' + esc(session.id) + '"' + (checked ? " checked" : "") +
          ' aria-label="选择会话">' +
          '<button class="session-main" type="button" data-open-session="' + esc(session.id) + '">' +
          '<div class="session-title">' + esc(session.title || session.source_session_id || "未命名会话") + "</div>" +
          '<div class="session-meta">' + sourceBadge(session.source) +
          '<span>' + esc(session.project_name || "未关联项目") + "</span>" +
          "<span>消息 " + fmtNum(session.message_count) + "</span>" +
          "<span>工具 " + fmtNum(session.tool_call_count) + "</span>" + status +
          "<span>" + esc(timeAgo(session.updated_at || session.created_at)) + "</span></div>" +
          (session.preview ? '<div class="session-preview">' + esc(session.preview) + copy + "</div>" : "") +
          "</button></div>";
      }).join("");
    }
    updateSelectionUi();
  }

  function updateSelectionUi() {
    const selectedCount = S.selected.size;
    $("session-selected-count").textContent = "已选 " + selectedCount + " 个会话";
    $("btn-clear-selection").disabled = selectedCount === 0;
    $("btn-export-selected").disabled = selectedCount === 0;
    if ($("btn-migration-export")) $("btn-migration-export").disabled = selectedCount === 0;
    if ($("btn-handoff-export")) $("btn-handoff-export").disabled = selectedCount === 0;
    const allBox = $("session-select-all");
    if (allBox) {
      const visible = visibleSessions();
      const selectedVisible = visible.filter((s) => S.selected.has(s.id)).length;
      allBox.checked = visible.length > 0 && selectedVisible === visible.length;
      allBox.indeterminate = selectedVisible > 0 && selectedVisible < visible.length;
      allBox.disabled = visible.length === 0;
    }
    updateSelectionSummaries();
  }

  function selectionSummaryText() {
    if (!S.selected.size) return "尚未选择会话。";
    const names = Array.from(S.selected).map((id) => {
      const info = S.selectionInfo.get(id);
      return info ? info.title : id;
    });
    const preview = names.slice(0, 3).map((name) => "“" + name + "”").join("、");
    return "已选 " + S.selected.size + " 个会话：" + preview + (names.length > 3 ? " 等" : "");
  }

  function updateSelectionSummaries() {
    const text = selectionSummaryText();
    if ($("migration-selection")) $("migration-selection").textContent = text;
    if ($("handoff-selection-summary")) $("handoff-selection-summary").textContent = text;
  }

  function updateSelectedFromInput(id, checked) {
    if (checked) {
      S.selected.add(id);
      if (!S.selectionInfo.has(id)) {
        const session = S.sessions.find((item) => item.id === id);
        if (session) {
          S.selectionInfo.set(id, {
            title: session.title || session.source_session_id || "未命名会话",
            source: session.source,
            messages: Number(session.message_count || 0),
          });
        }
      }
    } else {
      S.selected.delete(id);
    }
    updateSelectionUi();
  }

  function renderSearchResults() {
    const panel = $("search-results-panel");
    if (!panel) return;
    const query = S.sessionQuery.trim();
    if (!query) {
      panel.hidden = true;
      $("search-results").innerHTML = "";
      return;
    }
    panel.hidden = false;
    $("search-results-title").textContent = S.sessionSearchLoading
      ? "正在搜索…"
      : "· " + S.sessionHits.length + " 条匹配";
    const scopeParts = [];
    scopeParts.push("来源：" + (S.sessionFilters.source ? sourceLabel(S.sessionFilters.source) : "全部"));
    if (S.sessionFilters.project_id === "__unlinked__") {
      scopeParts.push("项目：未关联项目");
    } else if (S.sessionFilters.project_id) {
      const project = (S.sessionFilterData.projects || []).find((item) => item.id === S.sessionFilters.project_id);
      scopeParts.push("项目：" + (project ? project.name : S.sessionFilters.project_id));
    }
    $("search-results-scope").textContent = "范围 · " + scopeParts.join(" · ");
    if (S.sessionSearchLoading) {
      $("search-results").innerHTML = '<div class="empty">正在搜索真实消息原文…</div>';
      return;
    }
    if (S.sessionSearchError) {
      $("search-results").innerHTML = '<div class="warn-line">搜索失败：' + esc(S.sessionSearchError) + "</div>";
      return;
    }
    if (!S.sessionHits.length) {
      $("search-results").innerHTML = '<div class="empty">没有在消息原文中找到包含“' + esc(query) + '”的内容。</div>';
      return;
    }
    $("search-results").innerHTML = S.sessionHits.slice(0, 100).map((hit) => {
      const roleLabel = hit.role === "user" ? "用户" : hit.role === "assistant" ? "AI" : "系统";
      const title = hit.session_title || hit.session_source_session_id || hit.session_id;
      return '<button class="hit" type="button" data-hit-session="' + esc(hit.session_id) +
        '" data-hit-message="' + esc(hit.id) + '" data-hit-seq="' + esc(hit.seq) + '">' +
        '<div class="hit-top">' + sourceBadge(hit.source) + "<b>" + esc(title) + "</b>" +
        '<span class="hit-time">' + esc(fmtTime(hit.timestamp)) + "</span></div>" +
        '<div class="hit-snippet">' + highlightSnippet(hit.snippet || hit.content, query) + "</div>" +
        '<div class="hit-meta">' + roleLabel + " · " + esc(hit.project_name || "未关联项目") +
        " · 第 " + esc(hit.seq) + " 条" + (hit.match_start < 0 ? "（大小写匹配）" : "") + "</div></button>";
    }).join("");
  }

  function highlightSnippet(text, query) {
    const value = String(text || "");
    const q = String(query || "");
    if (!q) return esc(value);
    const pos = value.toLowerCase().indexOf(q.toLowerCase());
    if (pos < 0) return esc(value);
    return esc(value.slice(0, pos)) + "<mark>" + esc(value.slice(pos, pos + q.length)) + "</mark>" + esc(value.slice(pos + q.length));
  }

  async function runSessionSearch() {
    const query = S.sessionQuery.trim();
    const epoch = ++S.sessionSearchEpoch;
    S.sessionSearchError = "";
    if (!query) {
      S.sessionHits = [];
      S.sessionSearchLoading = false;
      renderSearchResults();
      renderSessions();
      return;
    }
    S.sessionSearchLoading = true;
    renderSearchResults();
    try {
      const body = { query, limit: 100 };
      if (S.sessionFilters.source) body.source = S.sessionFilters.source;
      if (S.sessionFilters.project_id) body.project_id = S.sessionFilters.project_id;
      const data = await api("unified/search", body);
      if (epoch !== S.sessionSearchEpoch || query !== S.sessionQuery.trim()) return;
      S.sessionHits = data.items || [];
      S.sessionSearchLoading = false;
      S.sessionSearchError = "";
      renderSearchResults();
      renderSessions();
    } catch (err) {
      if (epoch !== S.sessionSearchEpoch) return;
      S.sessionSearchLoading = false;
      S.sessionSearchError = err.message;
      S.sessionHits = [];
      renderSearchResults();
      renderSessions();
    }
  }

  function scheduleSessionSearch() {
    clearTimeout(S.searchTimer);
    S.searchTimer = setTimeout(() => { runSessionSearch(); }, 320);
  }

  async function openSession(sessionId, highlightMessageId) {
    if (!sessionId) return;
    S.activeSessionId = sessionId;
    S.highlightMessageId = highlightMessageId || "";
    renderSessions();
    const pane = $("session-detail");
    pane.innerHTML = '<div class="empty">正在加载会话原文…</div>';
    try {
      const data = await api("unified/messages", {
        session_id: sessionId,
        include_tools: S.includeTools,
      });
      if (S.activeSessionId !== sessionId) return;
      S.sessionDetail = data;
      renderSessionDetail();
      scrollToHighlight();
    } catch (err) {
      if (S.activeSessionId !== sessionId) return;
      pane.innerHTML = '<div class="warn-line">读取会话原文失败：' + esc(err.message) + "</div>";
    }
  }

  function renderSessionDetail() {
    const pane = $("session-detail");
    const data = S.sessionDetail;
    if (!data || !data.session) {
      pane.innerHTML = '<div class="empty">选择一个会话查看消息原文、限制说明与工具调用。</div>';
      return;
    }
    const session = data.session;
    const messages = data.messages || [];
    const tools = data.tool_calls || [];
    const status = session.capture_status || "captured";
    const statusCls = status === "captured" ? "ok" : "warn";
    const statusText = status === "captured" ? "完整采集" : status === "partial" ? "部分采集" : status;
    const limitations = session.limitations || [];
    const msgHtml = messages.length ? messages.map((msg) => {
      const roleLabel = msg.role === "user" ? "用户" : msg.role === "assistant" ? "AI" : "系统";
      const msgLimits = (msg.limitations || []).filter(Boolean);
      const attachments = msg.attachments || [];
      let extra = "";
      if (attachments.length) {
        extra += '<div class="msg-extra">附件 ' + attachments.length + " 项：" + esc(JSON.stringify(attachments)) + "</div>";
      }
      if (msgLimits.length) {
        extra += '<div class="msg-extra"><ul>' + msgLimits.map((item) => "<li>" + esc(item) + "</li>").join("") + "</ul></div>";
      }
      return '<article class="msg ' + esc(msg.role || "system") + '" data-message-id="' + esc(msg.id) + '" data-message-seq="' + esc(msg.seq) + '">' +
        '<div class="msg-head"><span class="msg-role">' + roleLabel + "</span>" +
        '<span class="msg-meta">#' + esc(msg.seq) + " · " + esc(fmtTime(msg.timestamp)) +
        (msg.capture_status && msg.capture_status !== "captured" ? " · " + esc(msg.capture_status) : "") + "</span></div>" +
        '<pre class="msg-content">' + esc(msg.content || "") + "</pre>" + (extra ? extra : "") + "</article>";
    }).join("") : '<div class="empty">该会话没有可显示的消息正文。</div>';

    let toolHtml = "";
    if (S.includeTools) {
      toolHtml = '<div class="tool-section"><h3>工具调用（' + fmtNum(tools.length) + "）</h3>" +
        (tools.length ? tools.map((tool) => (
          '<details class="tool-item"><summary><b>' + esc(tool.name) + "</b> · #" + esc(tool.seq) +
          " · " + esc(tool.status || "unknown") + " · " + esc(fmtTime(tool.timestamp)) + "</summary>" +
          '<pre>参数：' + esc(JSON.stringify(tool.arguments || {}, null, 2)) + "\n\n结果来源：" +
          esc(tool.result_source || "none") + "\n结果摘要：" + esc(tool.result_excerpt || "（未保存或来源未提供）") +
          ((tool.limitations || []).length ? "\n\n限制：\n" + esc((tool.limitations || []).join("\n")) : "") +
          "</pre></details>"
        )).join("") : '<div class="empty">该会话没有记录到工具调用。</div>') + "</div>";
    } else if (Number(session.tool_call_count || 0) > 0) {
      toolHtml = '<div class="hint" style="margin-top:10px">该会话包含 ' + fmtNum(session.tool_call_count) +
        " 次工具调用；勾选上方“显示工具调用”可按需读取（工具参数与结果默认不保存）。</div>";
    }

    pane.innerHTML =
      '<div class="session-detail-head"><div><div class="eyebrow">会话原文</div>' +
      "<h2>" + esc(session.title || session.source_session_id || "未命名会话") + "</h2>" +
      '<div class="detail-badges">' + sourceBadge(session.source) +
      '<span class="pill ' + statusCls + '">' + esc(statusText) + "</span>" +
      (session.project_name ? '<span class="pill neutral">' + esc(session.project_name) + "</span>" : '<span class="pill neutral">未关联项目</span>') +
      "</div></div>" +
      '<div class="detail-actions">' +
      '<label class="check-inline"><input type="checkbox" id="session-include-tools"' + (S.includeTools ? " checked" : "") + ">显示工具调用</label>" +
      '<button class="btn ghost small" type="button" data-copy="' + esc(session.id) + '">复制会话编号</button>' +
      '<button class="btn ghost small" type="button" data-export-one="' + esc(session.id) + '">导出此会话</button>' +
      "</div></div>" +
      (session.cwd ? '<div class="detail-path" title="项目所在目录">' + esc(session.cwd) + "</div>" : "") +
      '<div class="facts-grid">' +
      '<div class="fact"><span>消息</span><b>' + fmtNum(messages.length) + "</b></div>" +
      '<div class="fact"><span>工具调用</span><b>' + fmtNum(session.tool_call_count) + "</b></div>" +
      '<div class="fact"><span>创建时间</span><b>' + esc(fmtTime(session.created_at)) + "</b></div>" +
      '<div class="fact"><span>更新时间</span><b>' + esc(fmtTime(session.updated_at)) + "</b></div>" +
      "</div>" +
      '<details class="source-details" style="margin-bottom:10px"><summary>技术详情</summary><div class="facts-grid">' +
      '<div class="fact"><span>采集方式</span><code>' + esc(session.capture_method || "—") + "</code></div>" +
      '<div class="fact"><span>来源会话编号</span><code>' + esc(session.source_session_id || "—") + "</code></div>" +
      "</div></details>" +
      (limitations.length
        ? '<div class="limitations"><b>来源限制与采集说明</b><ul>' + limitations.map((item) => "<li>" + esc(item) + "</li>").join("") + "</ul></div>"
        : "") +
      sessionProjectLinkHtml(session) +
      '<div class="msg-list">' + msgHtml + "</div>" + toolHtml;
  }

  async function pickSessionProjectPath() {
    try {
      const data = await api("dialog/directory", { kind: "project_repo" });
      const input = $("session-link-project-path");
      if (input && data && data.path) input.value = data.path;
    } catch (err) {
      if (err.code !== "cancelled") toast("选择项目目录失败：" + err.message, true);
    }
  }

  async function linkSessionProject(sessionId) {
    const input = $("session-link-project-path");
    const rootPath = input ? input.value.trim() : "";
    if (!rootPath) {
      toast("请填写或选择包含项目源码的真实项目目录", true);
      return;
    }
    try {
      const data = await api("unified/session-link-project", {
        session_id: sessionId,
        root_path: rootPath,
      });
      const link = data.manual_project_link || {};
      const verification = link.verification || {};
      const stateText = verification.verified
        ? "项目归属：已核验（会话记录的项目目录位于所选项目内）"
        : "项目归属：用户声明未核验（会话记录的项目目录缺失或不匹配）";
      toast("已关联项目：" + ((data.project || {}).name || "") + " · " + stateText);
      await loadSessions();
      await openSession(sessionId, S.highlightMessageId || "");
    } catch (err) {
      toast("关联项目失败：" + err.message, true);
    }
  }

  function sessionProjectLinkHtml(session) {
    const link = session.metadata && session.metadata.manual_project_link;
    if (session.project_id) {
      if (!link || typeof link !== "object") return "";
      const source = link.source || {};
      const project = link.project || {};
      const verification = link.verification || {};
      const sourceLabelText = source.recording_status === "native_source_recorded"
        ? "原始来源记录保留（" + (source.kind || session.source || "unknown") + "）"
        : "来源记录不完整";
      const ownershipText = verification.verified
        ? "已核验（会话记录的项目目录位于所选项目内）"
        : "用户声明 · 未核验（会话记录的项目目录缺失或不匹配所选项目）";
      return '<div class="limitations"><b>项目关联核验（手动关联）</b><ul>' +
        "<li>来源核验：" + esc(sourceLabelText) + "</li>" +
        "<li>项目归属核验：" + esc(ownershipText) + "</li>" +
        "<li>关联项目：" + esc(project.name || project.root_path || "") + " · <code>" + esc(project.root_path || "") + "</code></li>" +
        "<li>关联依据：" + esc(verification.match_basis || "user_manual_selection") + " · 关联时间：" + esc(fmtTime(link.linked_at)) + "</li>" +
        "<li>" + esc(verification.note || "") + "</li></ul></div>";
    }
    return '<div class="limitations"><b>未关联项目</b>' +
      '<div class="hint">该历史会话没有项目归属，仍可在 AgentTransfer 内查看、搜索和归档。后续如需进行三端接手，可在这里手动关联一个真实项目目录（必须包含项目源码；优先 Git 仓库）。手动关联不会改写原始来源与消息内容，并会明确标记项目归属核验状态。</div>' +
      '<div class="input-row" style="margin-top:8px">' +
      '<input id="session-link-project-path" type="text" placeholder="选择或输入真实项目目录（包含项目源码）" autocomplete="off" spellcheck="false">' +
      '<button class="btn ghost small" type="button" data-pick-session-project="1">选择目录</button>' +
      '<button class="btn primary small" type="button" data-link-session-project="' + esc(session.id) + '">关联真实项目</button>' +
      '</div></div>';
  }

  function scrollToHighlight() {
    if (!S.highlightMessageId) return;
    const targetId = S.highlightMessageId;
    setTimeout(() => {
      const pane = $("session-detail");
      if (!pane) return;
      const nodes = pane.querySelectorAll("[data-message-id]");
      for (const node of nodes) {
        if (node.dataset.messageId === targetId) {
          node.classList.add("highlight");
          node.scrollIntoView({ block: "center", behavior: "smooth" });
          break;
        }
      }
    }, 60);
  }

  // ------------------------------------------------------------------
  // Export / import dialogs
  // ------------------------------------------------------------------
  function openExportModal(idsOverride) {
    const ids = (idsOverride && idsOverride.length) ? idsOverride.slice() : Array.from(S.selected);
    if (!ids.length) {
      toast("请先在会话列表中勾选要导出的会话", true);
      return;
    }
    S.exportIds = ids;
    const titles = ids.map((id) => {
      const info = S.selectionInfo.get(id);
      return info ? info.title : id;
    });
    $("export-modal-summary").textContent = "将导出 " + ids.length + " 个会话：" +
      titles.slice(0, 3).join("、") + (titles.length > 3 ? " 等" : "") + "。导出为 JSON 会话上下文包。";
    const defaults = (S.overview && S.overview.defaults) || {};
    $("export-path").value = defaults.export_path || "";
    if ($("export-redaction-mode")) $("export-redaction-mode").value = "redacted";
    $("export-path-error").hidden = true;
    $("btn-export-confirm").disabled = false;
    $("export-modal").hidden = false;
    $("export-path").focus();
  }

  function closeExportModal() {
    $("export-modal").hidden = true;
    S.exporting = false;
    $("btn-export-confirm").disabled = false;
  }

  async function pickExportPath() {
    try {
      const data = await api("dialog/save", {
        kind: "session_bundle",
        initial_path: $("export-path").value.trim(),
      });
      if (data && data.path) $("export-path").value = data.path;
    } catch (err) {
      if (err.code !== "cancelled") toast("选择保存位置失败：" + err.message, true);
    }
  }

  async function confirmExport() {
    if (S.exporting) return;
    const path = $("export-path").value.trim();
    const errorNode = $("export-path-error");
    if (!path) {
      errorNode.textContent = "请选择或输入导出文件路径。";
      errorNode.hidden = false;
      return;
    }
    errorNode.hidden = true;
    S.exporting = true;
    $("btn-export-confirm").disabled = true;
    const redactionMode = ($("export-redaction-mode") && $("export-redaction-mode").value) || "redacted";
    try {
      await api("unified/export-sessions", { session_ids: S.exportIds, path, redaction_mode: redactionMode });
      closeExportModal();
      toast("已开始导出 " + S.exportIds.length + " 个会话（" +
        (redactionMode === "redacted" ? "隐藏敏感信息的副本" : "保留原始内容的副本") + "）");
      await refreshJobsNow();
    } catch (err) {
      errorNode.textContent = err.message || "无法开始导出";
      errorNode.hidden = false;
      S.exporting = false;
      $("btn-export-confirm").disabled = false;
    }
  }

  async function pickImportFile() {
    try {
      const data = await api("dialog/file", { kind: "session_bundle" });
      if (data && data.path) {
        $("import-path").value = data.path;
        $("import-hint").textContent = "已选择文件：" + data.path;
      }
    } catch (err) {
      if (err.code !== "cancelled") toast("选择导入文件失败：" + err.message, true);
    }
  }

  async function startImport() {
    const path = $("import-path").value.trim();
    if (!path) {
      toast("请先选择或输入要导入的会话上下文包路径", true);
      $("import-path").focus();
      return;
    }
    try {
      const data = await api("unified/import-sessions", { path });
      toast("已开始导入会话上下文包");
      await refreshJobsNow();
      return data;
    } catch (err) {
      toast("无法开始导入：" + err.message, true);
      return null;
    }
  }

  // ------------------------------------------------------------------
  // Background jobs
  // ------------------------------------------------------------------
  function scheduleJobPoll() {
    clearTimeout(S.jobTimer);
    const active = (S.jobs || []).some(isActiveJob);
    S.jobTimer = setTimeout(fetchJobs, active ? 650 : 3500);
  }

  async function fetchJobs() {
    try {
      const data = await api("unified/jobs", { limit: 40 });
      handleJobs(data.jobs || []);
      if (data.trae_synced > 0 && S.page === "sessions" && S.sessionView !== "projects") {
        loadSessions();
      }
    } catch (_) {
      /* backend offline; next poll retries */
    }
    scheduleJobPoll();
  }

  async function refreshJobsNow() {
    clearTimeout(S.jobTimer);
    try {
      const data = await api("unified/jobs", { limit: 40 });
      handleJobs(data.jobs || []);
    } catch (_) { /* ignore */ }
    scheduleJobPoll();
  }

  function handleJobs(jobs) {
    const transitions = [];
    const nextMap = new Map();
    for (const job of jobs) {
      nextMap.set(job.id, job.status);
      const wasSeen = S.seenJobs.has(job.id);
      S.seenJobs.add(job.id);
      const oldStatus = S.jobStatusMap.get(job.id);
      if (wasSeen) {
        if (oldStatus && isActiveJob({ status: oldStatus }) && !isActiveJob(job)) {
          transitions.push(job);
        }
      } else if (!isActiveJob(job)) {
        const created = parseTime(job.created_at);
        if (created && Date.now() - created.getTime() < 20000) transitions.push(job);
      }
    }
    S.jobs = jobs;
    S.jobStatusMap = nextMap;
    renderTaskStrip();
    renderTaskCount();
    if (!$("task-drawer").hidden) renderTaskDrawer();
    if (S.page === "sessions") renderHandoffImportStatus();
    for (const job of transitions) onJobFinished(job);
  }

  async function onJobFinished(job) {
    const result = job.result || {};
    if (job.status === "succeeded") {
      if (job.kind === "scan") {
        const totals = result.totals || {};
        toast("扫描完成：索引 " + fmtNum(totals.sessions_indexed || 0) + " 个会话，" +
          "消息 " + fmtNum(totals.messages_indexed || 0) + " 条");
      } else if (job.kind === "export_sessions") {
        toast("导出完成：" + (result.path || "会话上下文包"));
      } else if (job.kind === "import_sessions") {
        const totals = result.totals || {};
        toast("导入完成：" + fmtNum(totals.imported_sessions || 0) + " 个会话，消息 " +
          fmtNum(totals.messages || 0) + " 条");
      } else {
        toast("任务完成：" + (job.label || job.kind));
      }
    } else if (job.status === "failed") {
      const reason = (job.error && job.error.message) || job.message || "未知错误";
      toast("任务失败：" + reason, true);
    } else if (job.status === "cancelled") {
      toast("任务已取消：" + (job.label || job.kind));
    }
    try {
      await refreshAfterJob(job);
    } catch (_) { /* ignore */ }
  }

  async function refreshAfterJob(job) {
    await loadOverview();
    if (S.page === "home") renderHome();
    else if (S.page === "projects") {
      await loadProjects();
      if (S.selectedProjectId) await openProjectDetail(S.selectedProjectId);
    } else if (S.page === "sessions") {
      await loadSessions();
      if (S.activeSessionId) await openSession(S.activeSessionId);
      if (S.sessionQuery.trim()) await runSessionSearch();
      renderHandoff();
    } else if (S.page === "history") {
      await loadHistory();
    } else if (S.page === "settings") {
      renderSettings();
    } else if (S.page === "give" || S.page === "receive" || S.page === "migration") {
      renderMigration();
    }
  }

  async function startScan(body) {
    try {
      const data = await api("unified/scan", body || {});
      const job = data.job || {};
      toast("已开始" + (job.label || "扫描") + "，可在后台任务中查看真实进度");
      await refreshJobsNow();
      return data;
    } catch (err) {
      toast("无法开始扫描：" + err.message, true);
      return null;
    }
  }

  async function cancelJob(jobId) {
    try {
      await api("unified/job-cancel", { job_id: jobId });
      toast("已请求取消任务");
      await refreshJobsNow();
    } catch (err) {
      toast("取消失败：" + err.message, true);
    }
  }

  async function retryJob(jobId) {
    try {
      const data = await api("unified/job-retry", { job_id: jobId });
      toast("已重新开始任务");
      await refreshJobsNow();
      return data;
    } catch (err) {
      toast("重试失败：" + err.message, true);
      return null;
    }
  }

  function renderTaskCount() {
    const active = (S.jobs || []).filter(isActiveJob);
    const badge = $("task-count");
    badge.hidden = active.length === 0;
    badge.textContent = String(active.length);
    $("btn-open-tasks").classList.toggle("has-active", active.length > 0);
  }

  function renderTaskStrip() {
    const strip = $("active-task-strip");
    const active = (S.jobs || []).filter(isActiveJob);
    if (!active.length) {
      strip.hidden = true;
      strip.innerHTML = "";
      return;
    }
    const job = active[0];
    const percent = Math.max(0, Math.min(100, Number(job.percent || 0)));
    const progressText = job.total ? " (" + (job.current || 0) + "/" + job.total + ")" : "";
    strip.hidden = false;
    strip.innerHTML =
      '<span class="task-strip-title">' + (active.length > 1 ? active.length + " 个任务 · " : "") + esc(job.label || job.kind) + "</span>" +
      '<span class="task-strip-msg">' + esc(job.message || job.stage || "") + esc(progressText) + "</span>" +
      '<div class="task-strip-bar"><span style="width:' + percent + '%"></span></div>' +
      '<span class="task-strip-pct">' + (job.percent != null ? percent + "%" : "…") + "</span>" +
      '<button class="btn ghost small" type="button" data-cancel-job="' + esc(job.id) + '"' + (job.cancel_requested ? " disabled" : "") + ">" +
      (job.cancel_requested ? "正在取消…" : "取消") + "</button>" +
      '<button class="btn ghost small" type="button" data-open-task-drawer="1">任务详情</button>';
  }

  function renderTaskDrawer() {
    const container = $("task-list");
    if (!container) return;
    const jobs = S.jobs || [];
    if (!jobs.length) {
      container.innerHTML = '<div class="empty">暂无后台任务。</div>';
      return;
    }
    container.innerHTML = jobs.map((job) => {
      const meta = jobStatusMeta(job.status);
      const active = isActiveJob(job);
      const percent = Math.max(0, Math.min(100, Number(job.percent || 0)));
      const logs = job.logs || [];
      const logItems = logs.slice(-40).map((entry) =>
        "<li>" + esc(entry.message || "") + "</li>"
      ).join("");
      let errorHtml = "";
      if (job.error) {
        errorHtml = '<div class="warn-line">' + esc(friendlyErrorText(job.error) || "任务失败") +
          '<details class="source-details" style="margin-top:6px"><summary>技术详情</summary>' +
          (job.error.code ? '<div>错误代码：<code class="mono">' + esc(job.error.code) + "</code></div>" : "") +
          (job.error.rawMessage || job.error.message ? '<div>原始信息：<span class="mono">' + esc(job.error.rawMessage || job.error.message) + "</span></div>" : "") +
          (job.error.detail ? '<div>详细信息：<span class="mono" style="white-space:pre-wrap">' + esc(job.error.detail) + "</span></div>" : "") +
          "</details></div>";
      }
      let resultText = "";
      if (job.result) {
        try {
          resultText = JSON.stringify(job.result, null, 2);
          if (resultText.length > 4000) resultText = resultText.slice(0, 4000) + "\n…";
        } catch (_) { resultText = ""; }
      }
      const actions = [];
      if (active) {
        actions.push('<button class="btn ghost small" type="button" data-cancel-job="' + esc(job.id) + '"' +
          (job.cancel_requested ? " disabled" : "") + ">" + (job.cancel_requested ? "正在取消…" : "取消") + "</button>");
      }
      if (job.status === "failed" || job.status === "cancelled") {
        actions.push('<button class="btn ghost small" type="button" data-retry-job="' + esc(job.id) + '">重试</button>');
      }
      return '<div class="task-item">' +
        '<div class="task-item-head"><b>' + esc(job.label || job.kind) + "</b>" +
        '<span class="pill ' + meta.cls + '">' + esc(job.cancel_requested && active ? "正在取消" : meta.label) + "</span></div>" +
        '<div class="task-msg">' + esc(job.message || job.stage || "") +
        (job.total ? " · " + (job.current || 0) + "/" + job.total : "") +
        " · " + esc(fmtTime(job.created_at)) + "</div>" +
        (active || job.status === "succeeded"
          ? '<div class="task-progress' + (job.percent == null ? " indeterminate" : "") + '"><span style="width:' + percent + '%"></span></div>'
          : "") +
        errorHtml +
        (actions.length ? '<div class="task-actions">' + actions.join("") + "</div>" : "") +
        '<details class="task-log"><summary>技术详情（任务日志 ' + logs.length + " 条与结果）</summary>" +
        (logItems ? "<ol>" + logItems + "</ol>" : "") +
        (resultText ? "<pre>" + esc(resultText) + "</pre>" : "") + "</details></div>";
    }).join("");
  }

  function openTaskDrawer() {
    $("task-drawer").hidden = false;
    renderTaskDrawer();
  }

  function closeTaskDrawer() {
    $("task-drawer").hidden = true;
  }

  // ------------------------------------------------------------------
  // Settings / tool connections
  // ------------------------------------------------------------------
  function renderSettings() {
    const ov = S.overview;
    if (!ov) return;
    const container = $("settings-sources");
    const views = ov.sources || [];
    if (!views.length) {
      container.innerHTML = '<div class="empty">暂无来源检测记录。</div>';
    } else {
      container.innerHTML = views.map((source) => {
        const cls = sourceStateClass(source.connection_state);
        const counts = source.counts || {};
        const live = S.sourcesLive[source.id];
        let hooksHtml = "";
        if (source.id === "trae" && source.hooks) {
          const hooks = source.hooks;
          const policy = hooks.policy && !hooks.policy.unreadable ? hooks.policy : null;
          const projectHooks = hooks.project_hooks || [];
          const projectText = projectHooks.length
            ? projectHooks.map((item) => item.project_name + (item.managed ? "（已配置）" : "（存在但非本工具写入）")).join("、")
            : "未在已索引项目中找到 .trae/hooks.json";
          hooksHtml = '<div class="hooks-box">' +
            "<b>自动采集记录</b>：" + (hooks.db_exists ? "已找到" : "缺失") + " <code>" + esc(hooks.db_path) + "</code><br>" +
            "<b>采集设置文件</b>：" + (hooks.policy_exists ? "已存在" : "未生成") +
            (policy ? " · paused=" + (policy.paused ? "true" : "false") : "") + "<br>" +
            "<b>全局自动采集配置</b>：" + (hooks.global_hooks_config_exists ? (hooks.global_hooks_managed ? "已配置本工具条目" : "存在，未写入本工具条目") : "未找到") +
            " · <code>" + esc(hooks.global_hooks_config) + "</code><br>" +
            "<b>项目自动采集</b>：" + esc(projectText) + "<br>" +
            "<b>最近接收</b>：" + esc(hooks.recent_received_at ? fmtTime(hooks.recent_received_at) : "暂无真实事件") +
            " · 事件副本 " + fmtNum(hooks.event_count || 0) + " 条</div>";
        }
        const caps = Object.keys(source.capabilities || {}).map((key) =>
          '<span class="cap-chip">' + esc(key) + "=" + esc(source.capabilities[key]) + "</span>"
        ).join("");
        const limitations = (source.limitations || []).map((item) => "<li>" + esc(item) + "</li>").join("");
        const liveHtml = live
          ? '<div class="live-result' + (live.bad ? " bad" : "") + '">' + esc(live.text) + "</div>"
          : "";
        const pauseAction = source.capture_paused ? "resume" : "pause";
        const pauseLabel = source.capture_paused ? "恢复记录" : "暂停记录";
        const enableAction = source.enabled ? "disable" : "enable";
        const enableLabel = source.enabled ? "停用来源" : "启用来源";
        return '<div class="source-card" data-source-card="' + esc(source.id) + '">' +
          '<div class="source-card-head"><div><h3>' + esc(source.label) + "</h3></div>" +
          '<span class="pill ' + cls + '">' + esc(source.state_label) + "</span></div>" +
          '<div class="source-stats">' +
          "<div><span>会话</span><b>" + fmtNum(counts.sessions) + "</b></div>" +
          "<div><span>消息</span><b>" + fmtNum(counts.messages) + "</b></div>" +
          "<div><span>工具</span><b>" + fmtNum(counts.tool_calls) + "</b></div>" +
          "<div><span>事件</span><b>" + fmtNum(counts.events) + "</b></div></div>" +
          '<div class="source-meta">最近扫描 ' + esc(fmtTime(source.last_scan_at)) +
          " · 最近活动 " + esc(fmtTime(source.last_activity_at)) +
          " · 启用 " + (source.enabled ? "是" : "否") + " · 采集暂停 " + (source.capture_paused ? "是" : "否") + "</div>" +
          '<div class="source-actions">' +
          '<button class="btn ghost small" type="button" data-source-action="test" data-source="' + esc(source.id) + '">测试连接</button>' +
          '<button class="btn ghost small" type="button" data-source-action="scan" data-source="' + esc(source.id) + '">立即扫描</button>' +
          '<button class="btn ghost small" type="button" data-source-action="' + pauseAction + '" data-source="' + esc(source.id) + '">' + pauseLabel + "</button>" +
          '<button class="btn ghost small" type="button" data-source-action="' + enableAction + '" data-source="' + esc(source.id) + '">' + enableLabel + "</button>" +
          "</div>" + liveHtml +
          '<details class="source-details"><summary>技术详情</summary>' +
          (source.data_path ? '<div class="source-path">数据位置：<code>' + esc(source.data_path) + "</code></div>" : '<div class="hint">未检测到数据路径。</div>') +
          hooksHtml + '<div class="cap-list">' + caps + "</div>" +
          (limitations ? "<ul>" + limitations + "</ul>" : '<div class="hint">没有来源限制说明。</div>') + "</details></div>";
      }).join("");
    }

    const settings = ov.capture_settings || {};
    $("setting-save-user").checked = settings.save_user_prompt !== false;
    $("setting-save-assistant").checked = settings.save_assistant_reply !== false;
    $("setting-save-tool-args").checked = settings.save_tool_arguments === true;
    $("setting-save-tool-results").checked = settings.save_tool_results === true;
    $("setting-save-attachments").checked = settings.save_attachments === true;
    $("setting-scope").value = settings.scope === "selected_projects" ? "selected_projects" : "all_authorized_projects";
    $("setting-retention").value = settings.retention || "keep_forever";
    $("setting-excluded").value = (settings.excluded_projects || []).join("\n");
    $("setting-authorized").value = (settings.authorized_projects || []).join("\n");
    const paused = settings.paused === true;
    const globalPill = $("global-capture-state");
    globalPill.className = "pill " + (paused ? "warn" : "ok");
    globalPill.textContent = paused ? "全部采集已暂停" : "采集记录中";
    $("btn-global-pause").textContent = paused ? "恢复全部采集" : "暂停全部采集";
    $("settings-save-result").textContent = S.settingsMessage || "";
    $("settings-database").innerHTML =
      '<div class="db-grid">' +
      '<div class="fact"><span>项目 / 会话</span><b>' + fmtNum(ov.counts.projects) + " / " + fmtNum(ov.counts.sessions) + "</b></div>" +
      '<div class="fact"><span>消息 / 工具调用</span><b>' + fmtNum(ov.counts.messages) + " / " + fmtNum(ov.counts.tool_calls) + "</b></div>" +
      '<div class="fact"><span>事件 / 迁移记录</span><b>' + fmtNum(ov.counts.events) + " / " + fmtNum(ov.counts.transfers) + "</b></div>" +
      '<div class="fact"><span>占用空间</span><b>' + esc(fmtBytes(ov.db_size_bytes)) + "</b></div>" +
      "</div>" +
      '<details class="source-details" style="margin-top:8px"><summary>技术详情</summary><div class="db-grid">' +
      '<div class="fact"><span>记录位置</span><code>' + esc(ov.db || "—") + "</code></div>" +
      '<div class="fact"><span>初始化状态</span><b>' + (ov.initialized ? "已初始化" : "未初始化") + "</b></div>" +
      '<div class="fact"><span>结构版本</span><b>v' + esc(ov.schema_version || "—") + "</b></div>" +
      '<div class="fact"><span>数据层版本</span><code>' + esc(ov.data_layer_version || "—") + "</code></div>" +
      "</div></details>";
    renderReliability();
  }

  function renderReliabilityResult() {
    const node = $("reliability-result");
    if (!node) return;
    const item = S.reliabilityResult;
    if (!item) {
      node.classList.add("hidden");
      return;
    }
    node.classList.remove("hidden");
    const data = item.data || {};
    if (item.kind === "error") {
      node.innerHTML = '<div class="warn-line">操作失败：' + esc(data.code || "") + " · " + esc(data.message || "未知错误") + "</div>";
      return;
    }
    if (item.kind === "integrity") {
      const statusMap = { ok: "完整可用", corrupt: "已损坏", schema_too_new: "schema 过新", missing: "未创建", empty: "空文件", unavailable: "不可用" };
      node.innerHTML = "<b>本地记录完整性检查</b>：" + esc(statusMap[data.status] || data.status || "—") +
        '<details class="source-details" style="margin-top:6px"><summary>技术详情</summary>' +
        "结构版本 v" + esc(data.schema_version == null ? "—" : data.schema_version) +
        " · 完整性 " + esc(data.integrity || "—") +
        " · 大小 " + esc(fmtBytes(data.size_bytes)) +
        " · 外键错误 " + fmtNum(data.foreign_key_errors || 0) +
        "</details>" +
        (data.recovery && data.recovery.suggestion ? "<div class=\"hint\">" + esc(data.recovery.suggestion) + "</div>" : "");
      return;
    }
    if (item.kind === "db_backup") {
      node.innerHTML = "<b>本地记录备份已创建</b>：" + esc(fmtBytes(data.size_bytes)) +
        '<details class="source-details" style="margin-top:6px"><summary>技术详情</summary>' +
        "备份位置：<code class=\"mono\">" + esc(data.path || "—") + "</code>" +
        " · 哈希（SHA-256）<code class=\"mono\">" + esc(data.sha256 || "") + "</code></details>";
      return;
    }
    if (item.kind === "db_restore") {
      const pre = data.pre_backup || {};
      const health = data.health || {};
      const prePath = pre.path || pre.backup_path || pre.preserved_corrupt_path || "";
      node.innerHTML = "<b>本地记录已从备份恢复</b>：状态 " + esc(health.status || "—") +
        '<details class="source-details" style="margin-top:6px"><summary>技术详情</summary>' +
        "备份位置：<code class=\"mono\">" + esc(data.backup_path || "—") + "</code>" +
        " · 结构版本 v" + esc(health.schema_version == null ? "—" : health.schema_version) +
        (prePath ? " · 恢复前快照 <code class=\"mono\">" + esc(prePath) + "</code>" : "") +
        "</details>" +
        '<div class="hint">恢复前已自动保留当前记录快照；如当前记录已损坏则保留损坏副本。</div>';
      return;
    }
    if (item.kind === "config_backup") {
      node.innerHTML = "<b>" + (data.reused ? "配置未变化，已复用现有备份" : "配置备份已创建") + "</b>：" +
        '<code class="mono">' + esc(data.backup_id || "—") + "</code> · " + esc(data.label || "") +
        (data.pre_rollback_backup_id ? " · 回滚前自动备份 " + esc(data.pre_rollback_backup_id) : "");
      return;
    }
    if (item.kind === "rollback") {
      node.innerHTML = "<b>配置回滚完成</b>：备份 <code class=\"mono\">" + esc(data.backup_id || "—") + "</code>" +
        " · " + (data.changed ? "已恢复并复核通过" : "当前配置已与备份一致（无需修改）") +
        (data.pre_rollback_backup_id ? " · 回滚前自动备份 <code class=\"mono\">" + esc(data.pre_rollback_backup_id) + "</code>" : "") +
        " · 文件 " + fmtNum((data.files || []).length) + " 个";
      return;
    }
    if (item.kind === "recover") {
      node.innerHTML = "<b>中断操作恢复检查完成</b>：发现并标记中断 " + fmtNum(data.interrupted_count || 0) +
        " 个 · 隔离未完成暂存 " + fmtNum((data.quarantined || []).length) +
        " 个 · 清理过期锁 " + fmtNum((data.stale_locks_removed || []).length) +
        " 个 · 活跃操作 " + fmtNum(data.active_count || 0) +
        (data.report_path ? '<div class="hint">恢复报告：<code class="mono">' + esc(data.report_path) + "</code></div>" : "");
      return;
    }
    if (item.kind === "redaction") {
      const counts = data.counts || {};
      const ruleHtml = Object.keys(counts).length
        ? Object.keys(counts).map((key) => '<span class="pill warn">' + esc(key) + " × " + fmtNum(counts[key]) + "</span>").join(" ")
        : '<span class="pill ok">未发现敏感信息</span>';
      node.innerHTML = "<b>隐藏敏感信息预览（仅本地显示）</b>：" + ruleHtml +
        '<pre class="mono" style="white-space:pre-wrap;margin:8px 0 0">' + esc(data.text || "") + "</pre>" +
        '<div class="hint">占位符已替换 API Key、密码、Token、私钥等；本地原始内容保持不变。</div>';
      return;
    }
    node.textContent = JSON.stringify(data);
  }

  function renderReliability() {
    const summary = $("reliability-summary");
    const list = $("config-backups-list");
    if (!summary || !list) return;
    const r = S.reliability;
    if (!r) {
      summary.innerHTML = '<div class="empty">' + (S.reliabilityLoading ? "正在读取可靠性状态…" : "尚未读取可靠性状态") + "</div>";
      list.innerHTML = "";
      renderReliabilityResult();
      return;
    }
    const db = r.database || {};
    const statusMap = {
      ok: ["ok", "完整可用"],
      corrupt: ["bad", "已损坏"],
      schema_too_new: ["warn", "schema 过新"],
      missing: ["neutral", "未创建"],
      empty: ["warn", "空文件"],
      unavailable: ["bad", "不可用"],
    };
    const meta = statusMap[db.status] || ["neutral", db.status || "未知"];
    const backups = r.database_backups || [];
    const notes = r.notes || [];
    summary.innerHTML =
      '<div class="db-grid">' +
        '<div class="fact"><span>本地记录状态</span><b><span class="pill ' + meta[0] + '">' + esc(meta[1]) + "</span></b></div>" +
        '<div class="fact"><span>最近备份</span><b>' + (db.last_backup
          ? esc(fmtTime(db.last_backup.modified_at)) + " · " + esc(fmtBytes(db.last_backup.size_bytes))
          : "尚无备份") + "</b></div>" +
        '<div class="fact"><span>备份数量</span><b>' + fmtNum(db.backup_count || backups.length) + "</b></div>" +
        '<div class="fact"><span>活跃 / 中断操作</span><b>' + fmtNum(r.active_operations ? r.active_operations.length : 0) +
          " / " + fmtNum(r.interrupted_count || 0) + "</b></div>" +
        '<div class="fact"><span>导出默认隐藏敏感信息</span><b>' + esc(r.redaction && r.redaction.default_export_mode === "redacted" ? "已启用" : "未启用") +
          " · 规则 " + fmtNum((r.redaction && r.redaction.rules) ? r.redaction.rules.length : 0) + " 条</b></div>" +
      "</div>" +
      '<details class="source-details" style="margin-top:6px"><summary>技术详情</summary><div class="db-grid">' +
        '<div class="fact"><span>完整性检查</span><b>' + esc(db.integrity || "—") + "</b></div>" +
        '<div class="fact"><span>结构版本</span><b>v' + esc(db.schema_version == null ? "—" : db.schema_version) + "</b></div>" +
        '<div class="fact"><span>记录库大小</span><b>' + esc(fmtBytes(db.size_bytes)) + "</b></div>" +
      "</div></details>" +
      (notes.length ? '<div class="warn-line">' + notes.map((n) => esc(n)).join("<br>") + "</div>" : "") +
      (backups.length ? '<details class="source-details"><summary>本地记录备份（' + fmtNum(backups.length) + '）</summary><div class="source-actions">' +
        backups.slice(0, 8).map((b) =>
          '<div class="row-item"><div class="row-main"><div class="row-meta"><code class="mono">' + esc(b.path) + "</code> · " +
          esc(fmtTime(b.modified_at)) + " · " + esc(fmtBytes(b.size_bytes)) + "</div></div>" +
          '<div class="row-side"><button class="btn ghost small" type="button" data-db-restore="' + esc(b.path) + '">用此备份恢复</button></div></div>'
        ).join("") +
        "</div></details>" : "") +
      '<div class="hint">配置变更前会自动备份；重复执行相同配置不会产生重复备份。本地记录备份点击“用此备份恢复”会先自动备份当前记录。</div>';
    const cfg = r.config_backups || [];
    list.innerHTML = cfg.length
      ? '<div class="section-title">配置备份与回滚</div>' + cfg.map((b) =>
        '<div class="row-item"><div class="row-main"><div class="row-title"><b>' + esc(b.label || b.backup_id) + "</b>" +
          '<span class="pill ' + (b.auto ? "neutral" : "info") + '">' + (b.auto ? "自动" : "手动") + "</span></div>" +
          '<div class="row-meta"><span class="mono">' + esc(b.backup_id) + "</span> · " + esc(fmtTime(b.created_at)) +
          " · 配置文件 " + fmtNum(b.file_count || 0) + " 个 · 来源 " + fmtNum(b.source_count || 0) + " 个</div></div>" +
          '<div class="row-side"><button class="btn ghost small" type="button" data-config-rollback="' + esc(b.backup_id) + '">回滚此配置</button></div></div>'
      ).join("")
      : '<div class="empty">尚无配置备份；修改设置前会自动备份，也可点击“备份当前配置”。</div>';
    renderReliabilityResult();
  }

  async function loadReliability(force) {
    if (S.reliabilityLoading) return;
    if (S.reliability && !force) {
      renderReliability();
      return;
    }
    S.reliabilityLoading = true;
    if (!S.reliability) renderReliability();
    try {
      S.reliability = await api("unified/reliability-status", {});
    } catch (err) {
      S.reliability = null;
      S.reliabilityResult = { kind: "error", data: { code: err.code, message: err.message } };
      toast("读取可靠性状态失败：" + (err.message || "未知错误"), true);
    } finally {
      S.reliabilityLoading = false;
      renderReliability();
    }
  }

  async function runReliabilityAction(kind, action, body, okMessage) {
    try {
      const data = await api(action, body || {});
      S.reliabilityResult = { kind, data };
      await loadReliability(true);
      if (kind === "rollback" || kind === "db_restore") {
        const ov = await loadOverview();
        if (ov && S.page === "settings") renderSettings();
      }
      renderReliability();
      if (okMessage) toast(okMessage);
      return data;
    } catch (err) {
      S.reliabilityResult = { kind: "error", data: { code: err.code, message: err.message } };
      renderReliability();
      toast((okMessage || "操作") + "失败：" + (err.message || "未知错误"), true);
      return null;
    }
  }

  function setSourceView(sourceView, extraSources) {
    if (!S.overview || !sourceView) return;
    const list = S.overview.sources || [];
    const index = list.findIndex((item) => item.id === sourceView.id);
    if (index >= 0) list[index] = sourceView;
    else list.push(sourceView);
    S.overview.sources = list;
    if (extraSources) S.overview.extra_sources = extraSources;
  }

  async function handleSourceAction(source, action) {
    if (!source || !action) return;
    if (action === "scan") {
      await startScan({ sources: [source] });
      return;
    }
    if (action === "test") {
      try {
        const data = await api("unified/source-test", { source });
        setSourceView(data.source, data.extra_sources);
        const detect = data.detect || {};
        const text = "测试完成于 " + new Date().toLocaleTimeString("zh-CN", { hour12: false }) +
          " · 状态 " + (detect.status || "unknown") + " · 发现 " + (detect.session_count != null ? detect.session_count : 0) + " 个会话" +
          (detect.event_count != null ? " · 事件 " + detect.event_count : "") +
          " · 最近 " + (detect.latest ? fmtTime(detect.latest) : "—") +
          " · " + (detect.detail || "");
        S.sourcesLive[source] = { text, bad: !detect.found || detect.status === "error" };
        renderSettings();
        toast("测试连接完成：" + (detect.detail || detect.status || ""));
      } catch (err) {
        S.sourcesLive[source] = { text: "测试失败：" + err.message, bad: true };
        renderSettings();
        toast("测试连接失败：" + err.message, true);
      }
      return;
    }
    try {
      const data = await api("unified/source-action", { source, action });
      if (data.source) setSourceView(data.source, data.extra_sources);
      if (data.sources) S.overview.sources = data.sources;
      if (data.extra_sources) S.overview.extra_sources = data.extra_sources;
      if (S.reliability) await loadReliability(true);
      renderSettings();
      if (S.page === "home") renderHome();
      if (S.page === "migration") renderMigration();
      const labels = { pause: "已暂停记录", resume: "已恢复记录", disable: "已停用来源", enable: "已启用来源" };
      toast(labels[action] || "操作完成");
    } catch (err) {
      toast("操作失败：" + err.message, true);
    }
  }

  async function saveCaptureSettings() {
    const patch = {
      save_user_prompt: $("setting-save-user").checked,
      save_assistant_reply: $("setting-save-assistant").checked,
      save_tool_arguments: $("setting-save-tool-args").checked,
      save_tool_results: $("setting-save-tool-results").checked,
      save_attachments: $("setting-save-attachments").checked,
      scope: $("setting-scope").value,
      retention: $("setting-retention").value.trim() || "keep_forever",
      excluded_projects: splitLines($("setting-excluded").value),
      authorized_projects: splitLines($("setting-authorized").value),
    };
    const button = $("btn-save-settings");
    button.disabled = true;
    $("settings-save-result").textContent = "正在保存…";
    try {
      const data = await api("unified/settings-update", { patch });
      if (S.overview) {
        S.overview.capture_settings = data.capture_settings;
        S.overview.sources = data.sources || S.overview.sources;
        S.overview.extra_sources = data.extra_sources || S.overview.extra_sources;
      }
      const sync = data.policy_sync || {};
      const syncText = sync.written ? "TRAE 策略已同步" : "未写 TRAE 策略文件";
      S.settingsMessage = "已保存 · " + syncText + (sync.path ? "：" + sync.path : "");
      S.sourcesLive = {};
      if (S.reliability) await loadReliability(true);
      renderSettings();
      toast("采集设置已保存");
    } catch (err) {
      S.settingsMessage = "保存失败：" + err.message;
      renderSettings();
      toast("保存失败：" + err.message, true);
    } finally {
      button.disabled = false;
    }
  }

  async function toggleGlobalPause() {
    if (!S.overview) return;
    const paused = S.overview.capture_settings && S.overview.capture_settings.paused === true;
    try {
      const data = await api("unified/settings-update", { patch: { paused: !paused } });
      S.overview.capture_settings = data.capture_settings;
      S.overview.sources = data.sources || S.overview.sources;
      S.overview.extra_sources = data.extra_sources || S.overview.extra_sources;
      const sync = data.policy_sync || {};
      S.settingsMessage = (!paused ? "已暂停全部采集" : "已恢复全部采集") +
        (sync.written ? " · TRAE 策略已同步" : "");
      if (S.reliability) await loadReliability(true);
      renderSettings();
      toast(!paused ? "已暂停全部采集" : "已恢复全部采集");
    } catch (err) {
      toast("操作失败：" + err.message, true);
    }
  }

  // ------------------------------------------------------------------
  // Migration / handoff / history
  // ------------------------------------------------------------------
  function switchToolLabel(toolId) {
    const item = ((S.switchOptions && S.switchOptions.sources) || []).find((s) => s.id === toolId);
    const names = { codex: "Codex", claude: "Claude Code", cursor: "Cursor", antigravity: "Antigravity", trae: "TRAE" };
    return (item && item.label) || names[toolId] || toolId || "—";
  }

  function switchDirectionInfo(source, target) {
    return ((S.switchOptions && S.switchOptions.directions) || []).find(
      (d) => d.source === source && d.target === target
    );
  }

  function switchMaxTokensValue() {
    const raw = String(($("switch-max-tokens") && $("switch-max-tokens").value) || "").trim();
    S.switchMaxTokens = raw;
    if (!raw) return null;
    const num = Number(raw);
    if (!Number.isFinite(num) || num <= 0 || Math.floor(num) !== num) return "bad";
    return num;
  }

  function switchSessionMap() {
    const data = (S.switchOptions && S.switchOptions.sessions_by_source) || {};
    return data[S.switchSource] || [];
  }

  function renderSwitchTargets() {
    const select = $("switch-target");
    if (!select) return;
    const targets = (S.switchOptions && S.switchOptions.targets) || [];
    if (!S.switchTarget || S.switchTarget === S.switchSource || !targets.some((t) => t.id === S.switchTarget)) {
      const preferred = ["claude", "trae", "cursor", "antigravity", "codex"].find(
        (id) => id !== S.switchSource && targets.some((t) => t.id === id)
      );
      S.switchTarget = preferred || ((targets.find((t) => t.id !== S.switchSource) || {}).id) || "";
    }
    select.innerHTML = targets.map((t) => {
      const disabled = t.id === S.switchSource ? " disabled" : "";
      return '<option value="' + esc(t.id) + '"' + disabled + ">" + esc(t.label) +
        (t.id === S.switchSource ? "（当前来源）" : "") + "</option>";
    }).join("");
    select.value = S.switchTarget;
    const hooks = $("switch-arm-hooks");
    if (hooks) {
      hooks.disabled = S.switchTarget !== "trae";
      hooks.checked = Boolean(S.switchArmHooks && S.switchTarget === "trae");
    }
  }

  function renderSwitchSessions(autoSelect) {
    const container = $("switch-sessions");
    const summary = $("switch-session-summary");
    if (!container || !summary) return;
    const sessions = [...switchSessionMap()].sort((a, b) =>
      String(b.updated_at || b.created_at || "").localeCompare(String(a.updated_at || a.created_at || ""))
    );
    const valid = new Set(sessions.map((s) => s.id));
    for (const id of [...S.switchSelected]) {
      if (!valid.has(id)) S.switchSelected.delete(id);
    }
    if (autoSelect && S.switchSelected.size === 0 && sessions.length) {
      S.switchSelected.add(sessions[0].id);
    }
    summary.textContent = "来源 " + switchToolLabel(S.switchSource) + " 共 " + sessions.length +
      " 个会话，已选 " + S.switchSelected.size + " 个";
    if (!sessions.length) {
      container.innerHTML = '<div class="empty">该项目在 ' + esc(switchToolLabel(S.switchSource)) +
        " 来源下没有已索引会话；请更换来源或返回会话中心扫描。</div>";
    } else {
      container.innerHTML = sessions.map((s) => {
        const checked = S.switchSelected.has(s.id) ? " checked" : "";
        const projectKey = s.project_id ? "" : "未归属项目";
        return '<label class="switch-session-option">' +
          '<input type="checkbox" data-switch-session="' + esc(s.id) + '"' + checked + ">" +
          '<div class="switch-session-main"><b>' + esc(s.title || "未命名会话") + "</b>" +
          '<div class="row-meta">' + esc(s.source_session_id || s.id) + " · " + fmtNum(s.message_count || 0) +
          " 条消息 · 工具 " + fmtNum(s.tool_call_count || 0) + " · 更新 " + esc(timeAgo(s.updated_at || s.created_at)) +
          (projectKey ? " · " + esc(projectKey) : "") + "</div></div>" +
          '<span class="pill neutral">' + esc(s.source || S.switchSource) + "</span></label>";
      }).join("");
    }
    updateSwitchButtons();
  }

  function updateSwitchNotes() {
    const repoNote = $("switch-repo-note");
    const directionNote = $("switch-direction-note");
    if (repoNote) {
      const project = (S.switchOptions && S.switchOptions.selected_project) || null;
      if (!project) {
        repoNote.textContent = "当前未选择项目；请先选择项目与来源会话。";
      } else {
        repoNote.textContent = "项目仓库：" + (project.root_path || "未记录") +
          "。目标工作区会从该仓库当前代码现场捕获隔离快照；不覆盖原仓库源码。";
      }
    }
    if (directionNote) {
      const dir = switchDirectionInfo(S.switchSource, S.switchTarget);
      const est = (S.switchOptions && S.switchOptions.token_estimation) || {};
      if (dir) {
        directionNote.textContent = "方向：" + dir.direction_label + " · 主方案：" + dir.primary_automation_label +
          "（" + dir.primary_automation_level + "） · 失败降级：" + dir.fallback_automation_label +
          "（" + dir.fallback_automation_level + "）。Token 估算：" + (est.method || "local_char_estimate_v1") + "。";
      } else {
        directionNote.textContent = "请选择不同的来源与目标 AI。";
      }
    }
  }

  function updateSwitchButtons() {
    const previewBtn = $("btn-switch-preview");
    const runBtn = $("btn-switch-run");
    if (!previewBtn || !runBtn) return;
    const busy = S.switchOptionsLoading || S.switchPreviewLoading || S.switchRunning ||
      !S.switchProjectId || S.switchSelected.size === 0;
    previewBtn.disabled = busy;
    previewBtn.textContent = S.switchPreviewLoading ? "正在预览…" : "预览迁移内容";
    runBtn.disabled = busy;
    runBtn.textContent = S.switchRunning ? "正在切换…" : "开始一键切换";
  }

  function applySwitchOptions(data) {
    S.switchOptions = data;
    const projects = data.projects || [];
    if (!S.switchProjectId || !projects.some((p) => p.id === S.switchProjectId)) {
      const preferred = projects.find((p) => p.id === S.selectedProjectId) || projects[0];
      S.switchProjectId = (preferred && preferred.id) || "";
    }
    const projectSelect = $("switch-project");
    projectSelect.innerHTML = projects.length
      ? projects.map((p) => '<option value="' + esc(p.id) + '">' + esc(p.name) +
          "（会话 " + fmtNum(p.session_count || 0) + "）</option>").join("")
      : '<option value="">暂无项目</option>';
    projectSelect.value = S.switchProjectId;

    const sources = data.sources || [];
    const bySource = data.sessions_by_source || {};
    if (!S.switchSource || !sources.some((s) => s.id === S.switchSource) ||
        !((bySource[S.switchSource] || []).length)) {
      const firstWith = sources.find((s) => (bySource[s.id] || []).length);
      S.switchSource = ((firstWith || sources[0]) || { id: "codex" }).id;
    }
    $("switch-source").innerHTML = sources.map((s) =>
      '<option value="' + esc(s.id) + '">' + esc(s.label) +
      "（" + fmtNum((bySource[s.id] || []).length) + " 个会话）</option>").join("");
    $("switch-source").value = S.switchSource;
    renderSwitchTargets();

    const modes = data.context_modes || [];
    if (!modes.some((m) => m.id === S.switchContextMode)) S.switchContextMode = "standard";
    $("switch-context-mode").innerHTML = modes.map((m) =>
      '<option value="' + esc(m.id) + '">' + esc(m.label) + "</option>").join("");
    $("switch-context-mode").value = S.switchContextMode;
    $("switch-execute-native").checked = S.switchExecuteNative;
    renderSwitchSessions(true);
    updateSwitchNotes();
  }

  async function initSwitchPage(force) {
    if (!force && S.switchOptions) {
      applySwitchOptions(S.switchOptions);
      return;
    }
    if (S.switchOptionsLoading) return;
    S.switchOptionsLoading = true;
    S.switchError = "";
    $("switch-session-summary").textContent = "正在加载项目与会话…";
    updateSwitchButtons();
    try {
      let pid = S.switchProjectId || S.selectedProjectId || "";
      let data = await api("unified/switch-options", { project_id: pid });
      if (!pid && data.projects && data.projects.length) {
        pid = data.projects[0].id;
        data = await api("unified/switch-options", { project_id: pid });
      }
      if (pid && data.selected_project) S.switchProjectId = pid;
      applySwitchOptions(data);
    } catch (err) {
      S.switchError = err.message || "加载失败";
      $("switch-session-summary").textContent = "加载切换选项失败：" + S.switchError;
      $("switch-sessions").innerHTML = '<div class="warn-line">' + esc(S.switchError) + "</div>";
      toast("加载切换选项失败：" + S.switchError, true);
    } finally {
      S.switchOptionsLoading = false;
      updateSwitchButtons();
    }
  }

  async function reloadSwitchForProject(projectId) {
    if (!projectId || S.switchOptionsLoading) return;
    S.switchProjectId = projectId;
    S.switchSelected.clear();
    S.switchPreview = null;
    $("switch-preview").classList.add("hidden");
    S.switchOptionsLoading = true;
    $("switch-session-summary").textContent = "正在加载项目会话…";
    updateSwitchButtons();
    try {
      const data = await api("unified/switch-options", { project_id: projectId });
      applySwitchOptions(data);
    } catch (err) {
      $("switch-session-summary").textContent = "加载失败：" + (err.message || "未知错误");
      toast("加载项目会话失败：" + (err.message || "未知错误"), true);
    } finally {
      S.switchOptionsLoading = false;
      updateSwitchButtons();
    }
  }

  function renderSwitchPreview() {
    const card = $("switch-preview");
    const content = $("switch-preview-content");
    const p = S.switchPreview;
    if (!p) {
      card.classList.add("hidden");
      return;
    }
    card.classList.remove("hidden");
    const stats = (p.context && p.context.stats) || {};
    const mem = (p.memory && p.memory.counts) || {};
    const plan = p.plan || {};
    const repo = p.repo || {};
    const reqs = ((p.memory && p.memory.requirements_preview) || []).slice(0, 5);
    content.innerHTML =
      '<div class="switch-summary-grid">' +
        '<div class="switch-kv"><span>方向</span><b>' + esc(p.direction_label) + "</b></div>" +
        '<div class="switch-kv"><span>会话 / 消息</span><b>' + fmtNum(p.totals.sessions) + " / " + fmtNum(p.totals.messages) + "</b></div>" +
        '<div class="switch-kv"><span>开发记忆</span><b>需求 ' + fmtNum(mem.requirements || 0) +
          " · 决策 " + fmtNum(mem.decisions || 0) + " · 任务 " + fmtNum(mem.tasks || 0) +
          " · 冲突 " + fmtNum(mem.conflicts || 0) + "</b></div>" +
        '<div class="switch-kv"><span>上下文 Token（估算）</span><b>' + fmtNum(stats.estimated_tokens || 0) +
          " · 上限 " + (p.context.max_tokens == null ? "未设置" : fmtNum(p.context.max_tokens)) + "</b></div>" +
        '<div class="switch-kv"><span>主方案</span><b>' + esc(plan.primary_automation_label || "") +
          " <span class=\"mono\">" + esc(plan.primary_automation_level || "") + "</span></b></div>" +
        '<div class="switch-kv"><span>失败降级</span><b>' + esc(plan.fallback_automation_label || "") + "</b></div>" +
        '<div class="switch-kv"><span>目标仓库</span><b>' + esc(repo.path || "未提供") +
          (repo.is_git
            ? "（Git 已就绪" + (repo.dirty_count ? "，未提交变更 " + fmtNum(repo.dirty_count) + " 项将进入快照" : "") + "）"
            : repo.has_project_code
              ? "（非 Git 完整源码项目：使用完整项目快照复制隔离工作区）"
              : "（目录缺失或不含项目源码：三端项目接手将被拒绝，可能降级材料）") + "</b></div>" +
      "</div>" +
      (function () {
        const cp = p.context_plan;
        if (!cp) return "";
        const counts = cp.counts || {};
        const selected = (cp.selected || []).slice(0, 8).map((item) =>
          "<li><code>" + esc(item.id) + "</code> · " + esc(item.role) + " · " + esc(item.category) +
          " / " + esc(item.status) + " · " + esc(item.reason || "") + "</li>").join("");
        const fallback = (cp.model_use || {}).fallback_reason;
        return '<div class="switch-context-plan"><b>新会话初始内容计划（估算）</b>：计划 <code>' + esc(cp.plan_id || "") +
          '</code> · 模式请求/实际 <code>' + esc(cp.mode_requested || "") + "/" + esc(cp.mode_used || "") +
          '</code> · 原因 <code>' + esc(cp.selection_reason || "") + "</code>" + (fallback ? " · 回退 <code>" + esc(fallback) + "</code>" : "") +
          "<br>载荷 " + fmtNum(cp.estimated_payload_tokens || 0) + " × " + esc(String(cp.safety_factor || 1.25)) + " = 占用 " +
          fmtNum(cp.budgeted_tokens || 0) + " ≤ 预算 " + fmtNum(cp.budget_tokens || 0) + " tokens（本地字符估算，余量只加一次）" +
          "<br>来源记录 " + fmtNum(counts.source_records || 0) + " · 可读消息 " + fmtNum(counts.readable_messages || 0) +
          " · 工具记录 " + fmtNum(counts.tool_records || 0) + " · 候选 " + fmtNum(counts.candidate_messages || 0) +
          " · 选中消息 " + fmtNum(counts.selected_messages || 0) + " · 选中片段 " + fmtNum(counts.selected_slices || 0) +
          " · 归档未加载 " + fmtNum(counts.archived_records || 0) +
          "<br>入口通道：" + esc((cp.entry_channels || []).join(", ")) + " · 历史索引：<code>" +
          esc((cp.retrieval || {}).history_index || "") + "</code>" +
          (selected ? '<ul class="tight">' + selected + "</ul>" : "") +
          "</div>";
      })() +
      (p.warnings && p.warnings.length
        ? '<div class="switch-warning-list"><b>预览提示</b><ul>' + p.warnings.map((w) => "<li>" + esc(w) + "</li>").join("") + "</ul></div>"
        : "") +
      (reqs.length
        ? '<div class="switch-preview-memory"><b>将带入的主要需求/约束</b><ul>' + reqs.map((r) =>
            "<li>" + esc(r.content || "") + ' <span class="pill neutral">' + esc(r.status || "") + "</span></li>").join("") + "</ul></div>"
        : "") +
      '<div class="hint">预览不创建线程、不修改目标仓库、不写入目标工具配置。</div>';
  }

  function renderSwitchResult() {
    const card = $("switch-result");
    const content = $("switch-result-content");
    const pill = $("switch-result-pill");
    const r = S.switchResult;
    if (!r) {
      card.classList.add("hidden");
      return;
    }
    card.classList.remove("hidden");
    const statusMap = {
      success: { cls: "ok", label: "成功" },
      degraded: { cls: "warn", label: "成功（已降级）" },
      failed: { cls: "bad", label: "失败" },
    };
    const meta = statusMap[r.status] || { cls: "neutral", label: r.status || "—" };
    pill.className = "pill " + meta.cls;
    pill.textContent = meta.label;
    const artifacts = r.artifacts || {};
    const hooks = r.hooks_injection || {};
    const passport = r.passport || {};
    const files = (artifacts.context_files || []).map((f) =>
      '<div class="switch-path-row"><span>' + esc(f.role || "context") + '</span><code class="mono">' +
      esc(f.path) + "</code></div>").join("");
    const warnings = (r.warnings || []).map((w) => "<li>" + esc(w) + "</li>").join("");
    const limitations = (r.limitations || []).map((w) => "<li>" + esc(w) + "</li>").join("");
    const errorLine = r.primary_error
      ? '<div class="warn-line">主方案失败：' + esc(r.primary_error.code || "") + " · " + esc(r.primary_error.message || "") + "</div>"
      : "";
    content.innerHTML =
      '<div class="switch-summary-grid">' +
        '<div class="switch-kv"><span>方向</span><b>' + esc(r.direction_label) + "</b></div>" +
        '<div class="switch-kv"><span>自动化程度</span><b>' + esc(r.automation_label || "—") +
          ' <span class="mono">' + esc(r.automation_level || "") + "</span></b></div>" +
        '<div class="switch-kv"><span>目标分发</span><b>' + esc(r.target_dispatch || "—") +
          (r.fallback_used ? " · 已降级：" + esc(r.fallback_reason || "") : "") + "</b></div>" +
        '<div class="switch-kv"><span>交接包</span><b>' + fmtNum(passport.turn_count || 0) + " 条消息 · 校验" +
          (passport.checksum_verified ? "通过" : "失败") + "</b></div>" +
        '<div class="switch-kv"><span>上下文 Token（估算）</span><b>' + fmtNum((r.context && r.context.stats && r.context.stats.estimated_tokens) || 0) +
          " · " + esc(r.context_mode_label || r.context_mode || "") + "</b></div>" +
        '<div class="switch-kv"><span>初始内容长度占用（估算）</span><b>' +
          (r.budget
            ? fmtNum(r.budget.estimated_payload_tokens || 0) + " × " + esc(String(r.budget.safety_factor || 1.25)) + " = " +
              fmtNum(r.budget.budgeted_tokens || 0) + " / " + fmtNum(r.budget.budget_tokens || 0) + " tokens"
            : "—") + "</b></div>" +
        '<div class="switch-kv"><span>实际状态（未实测不冒充通过）</span><b>' +
          (r.availability
            ? "入口存在=" + (r.availability.entry_exists ? "是" : "否") + " · 实际读到=" + esc(r.availability.content_loaded || "unknown") +
              " · 首条新消息=" + esc(r.availability.first_reply || "not_run")
            : "—") + "</b></div>" +
        ((r.claude_desktop || (r.attach && r.attach.claude_desktop))
          ? '<div class="switch-kv"><span>Claude 桌面端项目登记</span><b>' +
            (function () {
              const cd = r.claude_desktop || r.attach.claude_desktop;
              if (cd.status === "registered") {
                return "已写入「" + esc(cd.name || "") + "」（" + (cd.signed ? "已签名" : "未签名") + "）" +
                  (cd.desktop_app_running ? " · 检测到 Claude 桌面端正在运行，请完全退出后重启查看" : " · 请打开 Claude 桌面端查看");
              }
              return esc(cd.code || cd.reason || cd.status || "not_requested");
            })() + "</b></div>"
          : "") +
        '<div class="switch-kv"><span>TRAE 一次性接手提示</span><b>' + esc(({ armed: "已预备", not_requested: "未请求", failed: "失败", skipped: "未执行" })[hooks.status] || hooks.status || "未请求") + "</b></div>" +
      "</div>" +
      errorLine +
      '<details class="source-details" style="margin-top:8px"><summary>技术详情</summary>' +
      '<div class="switch-artifact-paths">' +
        (r.transfer_id ? '<div class="switch-path-row"><span>迁移记录编号</span><code class="mono">' + esc(r.transfer_id) + "</code></div>" : "") +
        (passport.passport_id ? '<div class="switch-path-row"><span>交接包编号</span><code class="mono">' + esc(passport.passport_id) + "</code></div>" : "") +
        ((r.context_plan || {}).plan_id ? '<div class="switch-path-row"><span>内容计划编号</span><code class="mono">' + esc(r.context_plan.plan_id) + "</code></div>" : "") +
        (hooks.event_type ? '<div class="switch-path-row"><span>接手提示事件</span><code class="mono">' + esc(hooks.event_type) + "</code></div>" : "") +
        (artifacts.workspace ? '<div class="switch-path-row"><span>目标工作区</span><code class="mono">' + esc(artifacts.workspace) + "</code></div>" : "") +
        (artifacts.materials_dir ? '<div class="switch-path-row"><span>交接材料</span><code class="mono">' + esc(artifacts.materials_dir) + "</code></div>" : "") +
        (artifacts.output_dir ? '<div class="switch-path-row"><span>降级材料目录</span><code class="mono">' + esc(artifacts.output_dir) + "</code></div>" : "") +
        (artifacts.handoff_file ? '<div class="switch-path-row"><span>交接上下文文件</span><code class="mono">' + esc(artifacts.handoff_file) + "</code></div>" : "") +
        '<div class="switch-path-row"><span>交接包目录</span><code class="mono">' + esc(artifacts.passport_dir || "") + "</code></div>" +
      "</div></details>" +
      '<div class="note">' + esc(r.context_note || "") + "</div>" +
      (files ? '<div class="switch-file-list"><b>已写入的上下文文件</b>' + files + "</div>" : "") +
      (warnings ? '<div class="switch-warning-list"><b>提示与降级记录</b><ul>' + warnings + "</ul></div>" : "") +
      (limitations ? '<div class="switch-limitation-list"><b>边界说明</b><ul>' + limitations + "</ul></div>" : "");
  }

  function switchContextOptions() {
    const mode = ($("switch-startup-mode") && $("switch-startup-mode").value) || "basic";
    const raw = String(($("switch-startup-budget") && $("switch-startup-budget").value) || "").trim();
    const options = { mode };
    if (raw !== "") {
      const num = Number(raw);
      if (!Number.isFinite(num) || num <= 0 || Math.floor(num) !== num) return "bad";
      options.budget_tokens = num;
    }
    return options;
  }

  function switchPreviewKey(ids, maxTokens, ctxOptions) {
    return JSON.stringify({
      project_id: S.switchProjectId,
      source: S.switchSource,
      target: S.switchTarget,
      session_ids: ids,
      context_mode: S.switchContextMode,
      max_tokens: maxTokens,
      execute_native: S.switchExecuteNative,
      context_options: ctxOptions,
    });
  }

  async function previewSwitch() {
    if (S.switchPreviewLoading || S.switchRunning) return;
    const ids = [...S.switchSelected];
    if (!ids.length) {
      toast("请至少选择一个来源会话", true);
      return;
    }
    if (!S.switchProjectId || !S.switchSource || !S.switchTarget) {
      toast("请选择项目、来源与目标", true);
      return;
    }
    const maxTokens = switchMaxTokensValue();
    if (maxTokens === "bad") {
      toast("Token 上限必须是正整数", true);
      return;
    }
    const ctxOptions = switchContextOptions();
    if (ctxOptions === "bad") {
      toast("初始内容长度限制必须是正整数", true);
      return;
    }
    S.switchPreviewLoading = true;
    updateSwitchButtons();
    try {
      const data = await api("unified/switch-preview", {
        project_id: S.switchProjectId,
        source: S.switchSource,
        target: S.switchTarget,
        session_ids: ids,
        context_mode: S.switchContextMode,
        max_tokens: maxTokens,
        execute_native: S.switchExecuteNative,
        context_options: ctxOptions,
      });
      S.switchPreview = data;
      S.switchPreviewOptions = ctxOptions;
      S.switchPreviewKey = switchPreviewKey(ids, maxTokens, ctxOptions);
      renderSwitchPreview();
      toast("已生成迁移预览（未执行切换）");
    } catch (err) {
      S.switchPreview = null;
      S.switchPreviewOptions = null;
      S.switchPreviewKey = "";
      toast("预览失败：" + (err.message || "未知错误"), true);
    } finally {
      S.switchPreviewLoading = false;
      updateSwitchButtons();
    }
  }

  async function runSwitchAction() {
    if (S.switchRunning || S.switchPreviewLoading) return;
    const ids = [...S.switchSelected];
    if (!ids.length) {
      toast("请至少选择一个来源会话", true);
      return;
    }
    if (!S.switchProjectId || !S.switchSource || !S.switchTarget) {
      toast("请选择项目、来源与目标", true);
      return;
    }
    const maxTokens = switchMaxTokensValue();
    if (maxTokens === "bad") {
      toast("Token 上限必须是正整数", true);
      return;
    }
    const ctxOptions = switchContextOptions();
    if (ctxOptions === "bad") {
      toast("初始内容长度限制必须是正整数", true);
      return;
    }
    const runCtxOptions = Object.assign({}, ctxOptions);
    let plannedSwitchId = null;
    const previewMatches = S.switchPreview && S.switchPreviewKey &&
      S.switchPreviewKey === switchPreviewKey(ids, maxTokens, ctxOptions);
    if (previewMatches) {
      if (S.switchPreview.planned_switch_id) plannedSwitchId = S.switchPreview.planned_switch_id;
      if (S.switchPreview.context_plan_sha256) runCtxOptions.plan_sha256 = S.switchPreview.context_plan_sha256;
    }
    S.switchRunning = true;
    updateSwitchButtons();
    try {
      const payload = {
        project_id: S.switchProjectId,
        source: S.switchSource,
        target: S.switchTarget,
        session_ids: ids,
        context_mode: S.switchContextMode,
        max_tokens: maxTokens,
        execute_native: S.switchExecuteNative,
        context_options: runCtxOptions,
        arm_trae_hooks: Boolean(S.switchArmHooks && S.switchTarget === "trae"),
        open: S.switchTarget === "trae",
        accept_git_snapshot: true,
      };
      if (plannedSwitchId) payload.planned_switch_id = plannedSwitchId;
      const data = await api("unified/switch-run", payload);
      S.switchResult = data;
      renderSwitchResult();
      const label = data.automation_label || data.automation_level || "目标";
      if (data.status === "degraded") {
        toast("切换完成但已降级：" + label + " · 原因 " + (data.fallback_reason || "见结果"), true);
      } else {
        toast("切换成功：" + label);
      }
      if (S.page === "history") loadHistory();
    } catch (err) {
      toast("切换失败：" + (err.message || "未知错误"), true);
    } finally {
      S.switchRunning = false;
      updateSwitchButtons();
    }
  }

  // ------------------------------------------------------------------
  // Phase 25: portable handoff packages + cross-device restore
  // ------------------------------------------------------------------
  function portableMaxTokensValue() {
    const raw = String(($("portable-max-tokens") && $("portable-max-tokens").value) || "").trim();
    S.portableMaxTokens = raw;
    if (!raw) return null;
    const num = Number(raw);
    if (!Number.isFinite(num) || num <= 0 || Math.floor(num) !== num) return "bad";
    return num;
  }

  function portableLines(id) {
    const node = $(id);
    if (!node) return [];
    return String(node.value || "").split(/\r?\n/).map((line) => line.trim()).filter(Boolean);
  }

  function portableSessionMap() {
    const data = (S.portableOptions && S.portableOptions.sessions_by_source) || {};
    return data[S.portableSource] || [];
  }

  function portablePayload(extra) {
    return Object.assign({
      project_id: S.portableProjectId,
      source: S.portableSource,
      session_ids: [...S.portableSelected],
      scope: S.portableScope,
      context_mode: S.portableContextMode,
      max_tokens: S.portableMaxTokens || null,
      redaction_mode: ($("portable-redaction-mode") && $("portable-redaction-mode").value) || "redacted",
      protected_files: portableLines("portable-protected-files"),
      check_commands: portableLines("portable-check-commands"),
    }, extra || {});
  }

  function updatePortableButtons() {
    const previewBtn = $("btn-portable-preview");
    const createBtn = $("btn-portable-create");
    const restoreBtn = $("btn-portable-restore");
    if (previewBtn) {
      const busy = S.portableOptionsLoading || S.portablePreviewLoading || S.portableCreating ||
        !S.portableProjectId || !S.portableSource || S.portableSelected.size === 0;
      previewBtn.disabled = busy;
      previewBtn.textContent = S.portablePreviewLoading ? "正在预览…" : "预览打包内容与验收配置";
    }
    if (createBtn) {
      const busy = S.portableOptionsLoading || S.portablePreviewLoading || S.portableCreating ||
        !S.portableProjectId || !S.portableSource || S.portableSelected.size === 0;
      createBtn.disabled = busy;
      createBtn.textContent = S.portableCreating ? "正在生成交接包…" : "生成 .agentpassport 交接包";
    }
    if (restoreBtn) {
      const busy = S.portableRestoring || S.portableUploading || !S.portableInspect || !S.portablePackagePath;
      restoreBtn.disabled = busy;
      restoreBtn.textContent = S.portableRestoring ? "正在恢复接手…" : "恢复接手（写入隔离目录）";
    }
  }

  function renderPortableNotes() {
    const note = $("portable-project-note");
    if (!note) return;
    const data = S.portableOptions;
    if (!data) return;
    const project = data.selected_project || null;
    const portable = data.portable || {};
    const stack = portable.selected_stack || null;
    const git = portable.selected_git || null;
    const scopeDef = (portable.scopes || []).find((item) => item.id === S.portableScope) || {};
    if (!project) {
      note.textContent = "当前没有可用项目；请先扫描来源或登记项目。";
      return;
    }
    const stackText = stack
      ? "技术栈：" + (stack.primary_label || stack.primary_type || "未识别") +
        (stack.languages && stack.languages.length ? "（" + stack.languages.join(" / ") + "）" : "") +
        (stack.manifests && stack.manifests.length ? " · 清单 " + stack.manifests.join(", ") : "")
      : "技术栈：项目目录缺失，无法检测";
    let gitText = "Git：";
    if (git && git.is_git) {
      gitText += "已就绪 · 基线 " + String(git.head || "").slice(0, 10) +
        (git.dirty_count ? " · 未提交变更 " + fmtNum(git.dirty_count) + " 项将进入快照" : " · 工作区干净");
    } else {
      gitText += "非 Git 项目（增量包不可用；完整项目包仅按文件快照交接并标注限制）";
    }
    note.textContent = "项目目录：" + (project.root_path || "未记录") + "。 " + stackText + "。 " + gitText +
      "。 当前范围：" + (scopeDef.label || S.portableScope) + " — " + (scopeDef.description || "") +
      " 单文件上限 " + Math.round(((portable.upload_max_bytes || 0) / 1024 / 1024)) + " MB。";
  }

  function renderPortableSessions(autoSelect) {
    const container = $("portable-sessions");
    const summary = $("portable-session-summary");
    if (!container || !summary) return;
    const sessions = [...portableSessionMap()].sort((a, b) =>
      String(b.updated_at || b.created_at || "").localeCompare(String(a.updated_at || a.created_at || ""))
    );
    const valid = new Set(sessions.map((s) => s.id));
    for (const id of [...S.portableSelected]) {
      if (!valid.has(id)) S.portableSelected.delete(id);
    }
    if (autoSelect && S.portableSelected.size === 0 && sessions.length) {
      S.portableSelected.add(sessions[0].id);
    }
    summary.textContent = "来源 " + switchToolLabel(S.portableSource) + " 共 " + sessions.length +
      " 个会话，已选 " + S.portableSelected.size + " 个";
    if (!sessions.length) {
      container.innerHTML = '<div class="empty">该项目在 ' + esc(switchToolLabel(S.portableSource)) +
        " 来源下没有已索引会话；请更换来源或返回会话中心扫描。</div>";
    } else {
      container.innerHTML = sessions.map((s) => {
        const checked = S.portableSelected.has(s.id) ? " checked" : "";
        return '<label class="switch-session-option">' +
          '<input type="checkbox" data-portable-session="' + esc(s.id) + '"' + checked + ">" +
          '<div class="switch-session-main"><b>' + esc(s.title || "未命名会话") + "</b>" +
          '<div class="row-meta">' + esc(s.source_session_id || s.id) + " · " + fmtNum(s.message_count || 0) +
          " 条消息 · 更新 " + esc(timeAgo(s.updated_at || s.created_at)) + "</div></div>" +
          '<span class="pill neutral">' + esc(s.source || S.portableSource) + "</span></label>";
      }).join("");
    }
    updatePortableButtons();
  }

  function renderPortableAssoc(assoc) {
    S.portableAssoc = assoc || null;
    const node = $("portable-assoc-status");
    if (!node) return;
    if (!assoc) {
      node.textContent = "尚未读取 .agentpassport 文件关联状态。";
      return;
    }
    if (!assoc.supported) {
      node.textContent = "文件关联仅支持 Windows 桌面端（当前平台：" + (assoc.platform || "unknown") + "）。";
      return;
    }
    if (assoc.registered) {
      node.textContent = "已注册 .agentpassport → " + (assoc.command || "") +
        (assoc.matches_current ? "（当前程序绑定一致）" : "（与当前程序命令不一致，可重新注册）");
    } else {
      node.textContent = "未注册 .agentpassport 文件关联；注册后可双击/文件关联打开交接包。";
    }
  }

  function applyPortableOptions(data) {
    S.portableOptions = data;
    const portable = data.portable || {};
    const projects = data.projects || [];
    if (!S.portableProjectId || !projects.some((p) => p.id === S.portableProjectId)) {
      const preferred = projects.find((p) => p.id === S.selectedProjectId) || projects[0];
      S.portableProjectId = (preferred && preferred.id) || "";
    }
    const projectSelect = $("portable-project");
    projectSelect.innerHTML = projects.length
      ? projects.map((p) => '<option value="' + esc(p.id) + '">' + esc(p.name) +
          "（会话 " + fmtNum(p.session_count || 0) + "）</option>").join("")
      : '<option value="">暂无项目</option>';
    projectSelect.value = S.portableProjectId;

    const sources = data.sources || [];
    const bySource = data.sessions_by_source || {};
    if (!S.portableSource || !sources.some((s) => s.id === S.portableSource) ||
        !((bySource[S.portableSource] || []).length)) {
      const firstWith = sources.find((s) => (bySource[s.id] || []).length);
      S.portableSource = ((firstWith || sources[0]) || { id: "codex" }).id;
    }
    $("portable-source").innerHTML = sources.map((s) =>
      '<option value="' + esc(s.id) + '">' + esc(s.label) +
      "（" + fmtNum((bySource[s.id] || []).length) + " 个会话）</option>").join("");
    $("portable-source").value = S.portableSource;

    const scopes = portable.scopes || [];
    const git = portable.selected_git || {};
    if (!scopes.some((item) => item.id === S.portableScope)) S.portableScope = portable.default_scope || "context";
    if (S.portableScope === "incremental" && !git.is_git) S.portableScope = "context";
    $("portable-scope").innerHTML = scopes.map((item) => {
      const disabled = item.id === "incremental" && !git.is_git ? " disabled" : "";
      return '<option value="' + esc(item.id) + '"' + disabled + ">" + esc(item.label) + "</option>";
    }).join("");
    $("portable-scope").value = S.portableScope;

    const modes = data.context_modes || [];
    if (!modes.some((m) => m.id === S.portableContextMode)) S.portableContextMode = "standard";
    $("portable-context-mode").innerHTML = modes.map((m) =>
      '<option value="' + esc(m.id) + '">' + esc(m.label) + "</option>").join("");
    $("portable-context-mode").value = S.portableContextMode;
    renderPortableSessions(true);
    renderPortableNotes();
    renderPortableAssoc(portable.file_association || null);
    updatePortableButtons();
  }

  async function initPortablePage(force) {
    if (!force && S.portableOptions) {
      applyPortableOptions(S.portableOptions);
      return;
    }
    if (S.portableOptionsLoading) return;
    S.portableOptionsLoading = true;
    $("portable-session-summary").textContent = "正在加载项目与会话…";
    updatePortableButtons();
    try {
      let pid = S.portableProjectId || S.selectedProjectId || "";
      let data = await api("unified/portable-options", { project_id: pid });
      if (!pid && data.projects && data.projects.length) {
        pid = data.projects[0].id;
        data = await api("unified/portable-options", { project_id: pid });
      }
      if (pid && data.selected_project) S.portableProjectId = pid;
      applyPortableOptions(data);
    } catch (err) {
      const message = err.message || "加载失败";
      $("portable-session-summary").textContent = "加载交接包选项失败：" + message;
      $("portable-sessions").innerHTML = '<div class="warn-line">' + esc(message) + "</div>";
      toast("加载交接包选项失败：" + message, true);
    } finally {
      S.portableOptionsLoading = false;
      updatePortableButtons();
    }
  }

  async function reloadPortableForProject(projectId) {
    if (!projectId || S.portableOptionsLoading) return;
    S.portableProjectId = projectId;
    S.portableSelected.clear();
    S.portablePreview = null;
    $("portable-preview").classList.add("hidden");
    S.portableOptionsLoading = true;
    $("portable-session-summary").textContent = "正在加载项目会话…";
    updatePortableButtons();
    try {
      const data = await api("unified/portable-options", { project_id: projectId });
      applyPortableOptions(data);
    } catch (err) {
      $("portable-session-summary").textContent = "加载失败：" + (err.message || "未知错误");
      toast("加载交接包项目失败：" + (err.message || "未知错误"), true);
    } finally {
      S.portableOptionsLoading = false;
      updatePortableButtons();
    }
  }

  function renderPortablePreview() {
    const card = $("portable-preview");
    const content = $("portable-preview-content");
    const p = S.portablePreview;
    if (!p) {
      card.classList.add("hidden");
      return;
    }
    card.classList.remove("hidden");
    const stack = p.tech_stack || {};
    const git = p.git || {};
    const plan = p.plan || {};
    const snapshotPlan = plan.snapshot_plan || null;
    const stats = (p.context && p.context.stats) || {};
    const mem = (p.memory && p.memory.counts) || {};
    const acceptance = p.acceptance || {};
    const commonChecks = ((acceptance.common && acceptance.common.checks) || []).map((c) => c.label || c.id);
    const projectChecks = ((acceptance.project_specific && acceptance.project_specific.checks) || []);
    const warnings = p.warnings || [];
    const limitations = p.limitations || [];
    content.innerHTML =
      '<div class="switch-summary-grid">' +
        '<div class="switch-kv"><span>打包范围</span><b>' + esc(p.scope_label) + ' <span class="mono">' + esc(p.scope) + "</span></b></div>" +
        '<div class="switch-kv"><span>项目 / 来源</span><b>' + esc(p.project.name) + " · " + esc(p.source_label) + "</b></div>" +
        '<div class="switch-kv"><span>会话 / 消息</span><b>' + fmtNum(p.totals.sessions) + " / " + fmtNum(p.totals.messages) + "</b></div>" +
        '<div class="switch-kv"><span>开发记忆</span><b>需求 ' + fmtNum(mem.requirements || 0) +
          " · 决策 " + fmtNum(mem.decisions || 0) + " · 任务 " + fmtNum(mem.tasks || 0) +
          " · 冲突 " + fmtNum(mem.conflicts || 0) + "</b></div>" +
        '<div class="switch-kv"><span>技术栈</span><b>' + esc(stack.primary_label || "未识别") +
          (stack.languages && stack.languages.length ? "（" + esc(stack.languages.join(" / ")) + "）" : "") + "</b></div>" +
        '<div class="switch-kv"><span>上下文 Token（估算）</span><b>' + fmtNum(stats.estimated_tokens || 0) +
          " · " + esc(p.context.mode_label || p.context.mode || "") + "</b></div>" +
        '<div class="switch-kv"><span>Git 基线</span><b>' + (git.is_git
          ? esc(String(git.head || "").slice(0, 12)) + (git.dirty_count ? " · 未提交 " + fmtNum(git.dirty_count) + " 项" : " · 干净")
          : "非 Git 项目") + "</b></div>" +
        '<div class="switch-kv"><span>文件快照</span><b>' + (snapshotPlan
          ? fmtNum(snapshotPlan.file_count) + " 个文件 · " + fmtNum(snapshotPlan.total_bytes) + " 字节"
          : "不包含（" + esc(p.scope) + "）") + "</b></div>" +
        '<div class="switch-kv"><span>敏感信息处理</span><b>' + (() => {
          const red = p.redaction || {};
          return red.applied
            ? "隐藏敏感信息的副本 · 检测 " + fmtNum(red.findings_count || 0) + " 处（本地原始记录保持不变）"
            : "保留原始内容的副本（未隐藏）· 检测 " + fmtNum(red.findings_count || 0) + " 处";
        })() + "</b></div>" +
      "</div>" +
      '<div class="note">' + esc(p.scope_description || "") + "</div>" +
      '<div class="switch-file-list"><b>通用验收配置（' + fmtNum(commonChecks.length) + " 项）</b><div>" +
        shortList(commonChecks) + "</div>" +
        "<b>项目特定检查（" + fmtNum(projectChecks.length) + " 项，默认不自动运行）</b>" +
        (projectChecks.length ? "<ul>" + projectChecks.map((c) =>
          "<li>" + esc(c.label || "项目检查") + '：<span class="mono">' + esc(c.command || "") +
          '</span> <span class="pill neutral">' + esc(c.origin || "stack") + "</span></li>").join("") + "</ul>"
          : '<div class="hint">未配置项目检查命令；可在下方输入，或接受技术栈建议后手动添加。</div>') +
      "</div>" +
      (warnings.length ? '<div class="switch-warning-list"><b>预览提示</b><ul>' + warnings.map((w) => "<li>" + esc(w) + "</li>").join("") + "</ul></div>" : "") +
      (limitations.length ? '<div class="switch-limitation-list"><b>边界说明</b><ul>' + limitations.map((w) => "<li>" + esc(w) + "</li>").join("") + "</ul></div>" : "") +
      '<div class="hint">预览只读取本地记录库与项目目录，不生成交接包、不执行命令。</div>';
  }

  function shortList(items) {
    return (items || []).map((item) => '<span class="pill neutral">' + esc(item) + "</span>").join(" ");
  }

  function renderPortableCreateResult() {
    const card = $("portable-create-result");
    const content = $("portable-create-content");
    const pill = $("portable-create-pill");
    const r = S.portableResult;
    if (!r) {
      card.classList.add("hidden");
      return;
    }
    card.classList.remove("hidden");
    pill.className = "pill ok";
    pill.textContent = "已生成并通过回读校验";
    const total = r.totals || {};
    const snapshot = r.snapshot || {};
    const warnings = r.warnings || [];
    const limitations = r.limitations || [];
    content.innerHTML =
      '<div class="switch-summary-grid">' +
        '<div class="switch-kv"><span>打包范围</span><b>' + esc(r.scope_label) + "</b></div>" +
        '<div class="switch-kv"><span>包体积</span><b>' + fmtNum(r.package_bytes) + " 字节</b></div>" +
        '<div class="switch-kv"><span>内嵌交接包 / 文件完整性</span><b>' +
          "内嵌交接包有效 · " + fmtNum((r.integrity && r.integrity.verified_files) || 0) + " 个文件校验通过</b></div>" +
        '<div class="switch-kv"><span>会话 / 消息 / 快照文件</span><b>' + fmtNum(total.sessions) + " / " +
          fmtNum(total.messages) + " / " + fmtNum(total.snapshot_files) + "</b></div>" +
        '<div class="switch-kv"><span>技术栈</span><b>' + esc((r.tech_stack && r.tech_stack.primary_label) || "未识别") + "</b></div>" +
        '<div class="switch-kv"><span>敏感信息处理</span><b>' + (() => {
          const red = r.redaction || {};
          const snap = (red.snapshot && red.snapshot.findings_count) || 0;
          return (red.applied
            ? "隐藏敏感信息的副本 · 已隐藏 " + fmtNum(red.findings_count || 0) + " 处"
            : "保留原始内容的副本（未隐藏）· 检测 " + fmtNum(red.findings_count || 0) + " 处") +
            (snap ? " · 源码快照疑似 " + fmtNum(snap) + " 处（未改写源码）" : "");
        })() + "</b></div>" +
      "</div>" +
      '<div class="switch-path-row" style="margin-top:8px"><span>交接包位置</span><code class="mono">' + esc(r.package_path) + "</code></div>" +
      '<details class="source-details" style="margin-top:6px"><summary>技术详情</summary>' +
        '<div class="switch-artifact-paths">' +
        (r.package_id ? '<div class="switch-path-row"><span>交接包编号</span><code class="mono">' + esc(r.package_id) + "</code></div>" : "") +
        (r.transfer_id ? '<div class="switch-path-row"><span>迁移记录编号</span><code class="mono">' + esc(r.transfer_id) + "</code></div>" : "") +
        (r.passport && r.passport.passport_id ? '<div class="switch-path-row"><span>内嵌交接包编号</span><code class="mono">' + esc(r.passport.passport_id) + "</code></div>" : "") +
        '<div class="switch-path-row"><span>文件哈希（SHA-256）</span><code class="mono">' + esc(r.package_sha256 || "") + "</code></div>" +
        "</div></details>" +
      (warnings.length ? '<div class="switch-warning-list"><b>提示</b><ul>' + warnings.map((w) => "<li>" + esc(w) + "</li>").join("") + "</ul></div>" : "") +
      (limitations.length ? '<div class="switch-limitation-list"><b>边界说明</b><ul>' + limitations.map((w) => "<li>" + esc(w) + "</li>").join("") + "</ul></div>" : "") +
      '<div class="hint">交接包已写入运行目录；可拖拽到下方导入区或复制到其他设备导入校验。</div>';
    if (r.package_path) {
      $("portable-import-path").value = r.package_path;
    }
    if (r.inspect) {
      S.portableInspect = r.inspect;
      S.portablePackagePath = r.package_path;
      renderPortableInspect();
    }
  }

  function renderPortableInspect() {
    const card = $("portable-inspect-card");
    const content = $("portable-inspect-content");
    const pill = $("portable-inspect-pill");
    const r = S.portableInspect;
    if (!r) {
      card.classList.add("hidden");
      return;
    }
    card.classList.remove("hidden");
    const ok = Boolean(r.integrity && r.integrity.ok);
    pill.className = "pill " + (ok ? "ok" : "bad");
    pill.textContent = ok ? "完整性校验通过" : "完整性校验失败";
    const stack = r.tech_stack || {};
    const snapshot = r.snapshot || {};
    const acceptance = r.acceptance || {};
    const checks = acceptance.project_checks || [];
    const warnings = r.warnings || [];
    const limitations = r.limitations || [];
    const mem = r.memory_counts || {};
    content.innerHTML =
      '<div class="switch-summary-grid">' +
        '<div class="switch-kv"><span>范围</span><b>' + esc(r.scope_label) + "</b></div>" +
        '<div class="switch-kv"><span>项目 / 技术栈</span><b>' + esc((r.project && r.project.name) || "—") + " · " +
          esc(stack.primary_label || "未识别") + "</b></div>" +
        '<div class="switch-kv"><span>会话 / 消息 / 文件</span><b>' + fmtNum(r.session_count) + " / " +
          fmtNum(r.message_count) + " / " + fmtNum((r.integrity && r.integrity.verified_files) || 0) + "</b></div>" +
        '<div class="switch-kv"><span>开发记忆</span><b>需求 ' + fmtNum(mem.requirements || 0) +
          " · 决策 " + fmtNum(mem.decisions || 0) + " · 任务 " + fmtNum(mem.tasks || 0) + "</b></div>" +
        '<div class="switch-kv"><span>代码现场</span><b>' + (r.git && r.git.is_git
          ? "代码版本 " + esc(String(r.git.head || "").slice(0, 12))
          : "无 Git 基线") +
          (snapshot.has_file_snapshot ? " · 完整文件快照 " + fmtNum(snapshot.file_count) + " 个文件" : "") +
          (snapshot.git_bundle && snapshot.git_bundle.present ? " · 含代码仓库快照" : "") + "</b></div>" +
        '<div class="switch-kv"><span>验收配置</span><b>通用 ' + fmtNum((acceptance.common_checks || []).length) +
          " 项 · 项目特定 " + fmtNum(checks.length) +
          (acceptance.protected_files && acceptance.protected_files.length
            ? " · 受保护文件 " + fmtNum(acceptance.protected_files.length) : "") + "</b></div>" +
        '<div class="switch-kv"><span>敏感信息处理</span><b>' + (() => {
          const red = r.redaction || {};
          const snap = (red.snapshot && red.snapshot.findings_count) || 0;
          if (!red.mode) return "历史交接包未记录敏感信息处理方式";
          return (red.applied
            ? "隐藏敏感信息的副本 · 已隐藏 " + fmtNum(red.findings_count || 0) + " 处"
            : "保留原始内容的副本（未隐藏）· 检测 " + fmtNum(red.findings_count || 0) + " 处") +
            (snap ? " · 源码快照疑似 " + fmtNum(snap) + " 处" : "");
        })() + "</b></div>" +
      "</div>" +
      (((r.duplicate_import && r.duplicate_import.seen) || (r.upload && r.upload.reused))
        ? '<div class="note">重复导入保护：' +
          (r.upload && r.upload.reused
            ? "相同内容已导入过，已复用暂存副本并跳过重复保存（累计打开 " +
              fmtNum((r.duplicate_import && r.duplicate_import.seen_count) || 0) + " 次）。"
            : "该交接包此前已打开/导入 " + fmtNum(r.duplicate_import.seen_count || 0) +
              " 次，恢复时会按重复保护策略阻止覆盖同一目标。") + "</div>"
        : "") +
      '<div class="switch-path-row" style="margin-top:8px"><span>交接包位置</span><code class="mono">' + esc(r.package_path) + "</code></div>" +
      '<details class="source-details" style="margin-top:6px"><summary>技术详情</summary><div class="switch-artifact-paths">' +
        (r.package_id ? '<div class="switch-path-row"><span>交接包编号</span><code class="mono">' + esc(r.package_id) + "</code></div>" : "") +
        (r.passport && r.passport.passport_id ? '<div class="switch-path-row"><span>内嵌交接包编号</span><code class="mono">' + esc(r.passport.passport_id) + "</code></div>" : "") +
        (r.staged_path ? '<div class="switch-path-row"><span>拖拽导入暂存位置</span><code class="mono">' + esc(r.staged_path) + "</code></div>" : "") +
        '<div class="switch-path-row"><span>文件哈希（SHA-256）</span><code class="mono">' + esc(r.package_sha256 || "") + "</code></div>" +
        '<div class="switch-path-row"><span>交接材料</span><code class="mono">' + esc(r.materials && r.materials.handoff_path || "") +
          " · " + esc(r.materials && r.materials.context_path || "") + "</code></div>" +
      "</div></details>" +
      (checks.length ? '<div class="switch-file-list"><b>项目特定检查（需恢复时显式运行）</b><ul>' +
        checks.map((c) => "<li>" + esc(c.label || "项目检查") + '：<span class="mono">' + esc(c.command || "") + "</span></li>").join("") +
        "</ul></div>" : "") +
      (warnings.length ? '<div class="switch-warning-list"><b>提示</b><ul>' + warnings.map((w) => "<li>" + esc(w) + "</li>").join("") + "</ul></div>" : "") +
      (limitations.length ? '<div class="switch-limitation-list"><b>边界说明</b><ul>' + limitations.map((w) => "<li>" + esc(w) + "</li>").join("") + "</ul></div>" : "") +
      '<div class="hint">导入预览只做只读校验，不执行包内代码或命令。</div>';
    S.portablePackagePath = r.package_path || "";
    if (!$("portable-import-path").value && r.package_path) $("portable-import-path").value = r.package_path;
    updatePortableButtons();
  }

  function portableCheckStatus(status) {
    return {
      passed: { cls: "ok", label: "通过" },
      failed: { cls: "bad", label: "失败" },
      timeout: { cls: "bad", label: "超时" },
      not_run: { cls: "warn", label: "未运行（不算通过）" },
      not_applicable: { cls: "neutral", label: "不适用" },
    }[status] || { cls: "neutral", label: status || "—" };
  }

  function renderPortableCheckList(title, checks, withCommand) {
    if (!checks || !checks.length) return "";
    return '<div class="switch-file-list"><b>' + esc(title) + "</b><ul>" + checks.map((c) => {
      const meta = portableCheckStatus(c.status);
      return '<li><span class="pill ' + meta.cls + '">' + esc(meta.label) + "</span> " +
        esc(c.label || c.id) +
        (withCommand && c.command ? '：<span class="mono">' + esc(c.command) + "</span>" : "") +
        (c.detail ? '<div class="hint">' + esc(c.detail) + "</div>" : "") + "</li>";
    }).join("") + "</ul></div>";
  }

  function renderPortableRestoreResult() {
    const card = $("portable-restore-card");
    const content = $("portable-restore-content");
    const pill = $("portable-restore-pill");
    const r = S.portableRestoreResult;
    if (!r) {
      card.classList.add("hidden");
      return;
    }
    card.classList.remove("hidden");
    const statusMap = {
      success: { cls: "ok", label: "恢复成功" },
      degraded: { cls: "warn", label: "恢复成功（已降级）" },
      failed: { cls: "bad", label: "恢复失败" },
    };
    const meta = statusMap[r.status] || { cls: "neutral", label: r.status || "—" };
    pill.className = "pill " + meta.cls;
    pill.textContent = meta.label;
    const acc = r.acceptance || {};
    const accMap = {
      passed: { cls: "ok", label: "验收全部通过" },
      partial: { cls: "warn", label: "部分检查未运行/不完整" },
      failed: { cls: "bad", label: "验收存在失败项" },
    };
    const accMeta = accMap[acc.overall] || { cls: "neutral", label: acc.overall || "未执行" };
    const git = r.git || {};
    const snapshot = r.snapshot || {};
    const summary = acc.summary || {};
    const warnings = r.warnings || [];
    const limitations = r.limitations || [];
    content.innerHTML =
      '<div class="switch-summary-grid">' +
        '<div class="switch-kv"><span>恢复状态</span><b>' + esc(meta.label) + "</b></div>" +
        '<div class="switch-kv"><span>交接包 / 范围</span><b>' + esc(r.scope_label) + "</b></div>" +
        '<div class="switch-kv"><span>验收总体</span><b><span class="pill ' + accMeta.cls + '">' + esc(accMeta.label) +
          "</span> · 通用 " + fmtNum(summary.common_passed || 0) + "/" + fmtNum(summary.common_total || 0) +
          " · 项目 " + fmtNum(summary.project_passed || 0) + "/" + fmtNum(summary.project_total || 0) + "</b></div>" +
        '<div class="switch-kv"><span>代码现场</span><b>' + (git.restored ? "已恢复" +
          (git.head ? " · 代码版本 " + esc(String(git.head).slice(0, 12)) : "")
          : "未恢复代码现场") + "</b></div>" +
        '<div class="switch-kv"><span>快照文件</span><b>' + fmtNum(snapshot.restored_files || 0) + " 个恢复 · " +
          fmtNum(snapshot.verified_files || 0) + " 个校验</b></div>" +
        '<div class="switch-kv"><span>项目特定命令执行</span><b>' +
          (acc.run_project_checks ? "已显式请求执行" : "未请求执行（未运行不算通过）") + "</b></div>" +
      "</div>" +
      (r.error ? '<div class="warn-line">恢复失败：' + esc(r.error.message || "请查看技术详情") + "</div>" : "") +
      (r.workspace ? '<div class="switch-path-row" style="margin-top:8px"><span>接收工作区</span><code class="mono">' + esc(r.workspace) + "</code></div>" : "") +
      '<details class="source-details" style="margin-top:6px"><summary>技术详情</summary><div class="switch-artifact-paths">' +
        (r.package_id ? '<div class="switch-path-row"><span>交接包编号</span><code class="mono">' + esc(r.package_id) + "</code></div>" : "") +
        (r.transfer_id ? '<div class="switch-path-row"><span>迁移记录编号</span><code class="mono">' + esc(r.transfer_id) + "</code></div>" : "") +
        (r.error && r.error.code ? '<div class="switch-path-row"><span>错误代码</span><code class="mono">' + esc(r.error.code) + "</code></div>" : "") +
        (r.error && r.error.detail ? '<div class="switch-path-row"><span>原始信息</span><code class="mono">' + esc(r.error.detail) + "</code></div>" : "") +
        (r.restore_dir ? '<div class="switch-path-row"><span>恢复记录目录</span><code class="mono">' + esc(r.restore_dir) + "</code></div>" : "") +
        (r.materials_dir ? '<div class="switch-path-row"><span>交接材料</span><code class="mono">' + esc(r.materials_dir) + "</code></div>" : "") +
        (r.handoff_file ? '<div class="switch-path-row"><span>交接说明</span><code class="mono">' + esc(r.handoff_file) + "</code></div>" : "") +
        (git.mode ? '<div class="switch-path-row"><span>恢复方式</span><code class="mono">' + esc(git.mode) + "</code></div>" : "") +
      "</div></details>" +
      (acc.schema_version ? renderPortableCheckList("通用验收（不依赖固定业务函数名/提交 SHA）", acc.common && acc.common.checks, false) +
        renderPortableCheckList("项目特定验收（未运行/缺少工具不会标记通过）", acc.project_specific && acc.project_specific.checks, true) : "") +
      (warnings.length ? '<div class="switch-warning-list"><b>提示与降级记录</b><ul>' + warnings.map((w) => "<li>" + esc(w) + "</li>").join("") + "</ul></div>" : "") +
      (limitations.length ? '<div class="switch-limitation-list"><b>边界说明</b><ul>' + limitations.map((w) => "<li>" + esc(w) + "</li>").join("") + "</ul></div>" : "");
  }

  async function previewPortableAction() {
    if (S.portablePreviewLoading || S.portableCreating) return;
    if (!S.portableProjectId || !S.portableSource || S.portableSelected.size === 0) {
      toast("请选择项目、来源与至少一个会话", true);
      return;
    }
    const maxTokens = portableMaxTokensValue();
    if (maxTokens === "bad") {
      toast("Token 上限必须是正整数", true);
      return;
    }
    S.portablePreviewLoading = true;
    updatePortableButtons();
    try {
      const data = await api("unified/portable-preview", portablePayload({ max_tokens: maxTokens }));
      S.portablePreview = data;
      renderPortablePreview();
      toast("已生成交接包预览（未生成文件）");
    } catch (err) {
      toast("预览失败：" + (err.message || "未知错误"), true);
    } finally {
      S.portablePreviewLoading = false;
      updatePortableButtons();
    }
  }

  async function createPortableAction() {
    if (S.portableCreating || S.portablePreviewLoading) return;
    if (!S.portableProjectId || !S.portableSource || S.portableSelected.size === 0) {
      toast("请选择项目、来源与至少一个会话", true);
      return;
    }
    const maxTokens = portableMaxTokensValue();
    if (maxTokens === "bad") {
      toast("Token 上限必须是正整数", true);
      return;
    }
    S.portableCreating = true;
    updatePortableButtons();
    try {
      const data = await api("unified/portable-create", portablePayload({ max_tokens: maxTokens }));
      S.portableResult = data;
      S.portablePreview = data.inspect ? null : S.portablePreview;
      renderPortableCreateResult();
      toast("交接包已生成：" + data.package_name);
      if (S.page === "history") loadHistory();
    } catch (err) {
      toast("生成交接包失败：" + (err.message || "未知错误"), true);
    } finally {
      S.portableCreating = false;
      updatePortableButtons();
    }
  }

  async function uploadPortableFile(file) {
    if (!file) return;
    const max = (S.portableOptions && S.portableOptions.portable && S.portableOptions.portable.upload_max_bytes) || 64 * 1024 * 1024;
    if (file.size > max) {
      toast("交接包超过上传大小限制", true);
      return;
    }
    S.portableUploading = true;
    $("portable-import-status").textContent = "正在上传并校验 " + (file.name || "交接包") + " …";
    updatePortableButtons();
    try {
      const response = await fetch("/api/portable/upload?filename=" + encodeURIComponent(file.name || "upload.agentpassport"), {
        method: "POST",
        headers: { "Content-Type": "application/octet-stream", "X-AT-Token": TOKEN },
        body: file,
        cache: "no-store",
      });
      let payload = null;
      try {
        payload = await response.json();
      } catch (_) {
        throw new ApiError("本地后端返回了非 JSON 响应（HTTP " + response.status + "）");
      }
      if (!response.ok || !payload.ok) {
        const info = payload.error || {};
        throw new ApiError(info.message || ("HTTP " + response.status), info);
      }
      S.portableInspect = payload.data;
      renderPortableInspect();
      $("portable-import-path").value = payload.data.staged_path || payload.data.package_path || "";
      $("portable-import-status").textContent = "拖拽导入并校验通过：" + (payload.data.staged_path || file.name) +
        " · 文件 " + fmtNum((payload.data.integrity && payload.data.integrity.verified_files) || 0) + " 个完整性校验通过";
      toast("交接包已导入并校验通过");
    } catch (err) {
      $("portable-import-status").textContent = "导入失败：" + (err.message || "未知错误");
      toast("导入交接包失败：" + (err.message || "未知错误"), true);
    } finally {
      S.portableUploading = false;
      updatePortableButtons();
    }
  }

  async function inspectPortablePathAction() {
    const path = String($("portable-import-path").value || "").trim();
    if (!path) {
      toast("请输入 .agentpassport 文件路径", true);
      return;
    }
    $("portable-import-status").textContent = "正在校验 " + path + " …";
    try {
      const data = await api("unified/portable-inspect", { package_path: path });
      S.portableInspect = data;
      renderPortableInspect();
      $("portable-import-status").textContent = "只读校验通过：" + path + " · 内嵌交接包有效 · 文件完整性通过";
      toast("交接包校验通过");
    } catch (err) {
      $("portable-import-status").textContent = "校验失败：" + (err.message || "未知错误");
      toast("交接包校验失败：" + (err.message || "未知错误"), true);
    }
  }

  async function restorePortableAction() {
    if (S.portableRestoring || S.portableUploading) return;
    const packagePath = String(S.portablePackagePath || $("portable-import-path").value || "").trim();
    if (!packagePath) {
      toast("请先导入并校验交接包", true);
      return;
    }
    S.portableRestoring = true;
    S.portableRestoreResult = null;
    updatePortableButtons();
    try {
      const data = await api("unified/portable-restore", {
        package_path: packagePath,
        repo: String($("portable-restore-repo").value || "").trim(),
        target_dir: String($("portable-restore-target").value || "").trim(),
        run_project_checks: Boolean($("portable-run-checks").checked),
      });
      S.portableRestoreResult = data;
      renderPortableRestoreResult();
      const acc = (data.acceptance && data.acceptance.overall) || "";
      if (data.status === "failed") toast("恢复失败：" + ((data.error && data.error.message) || "见结果"), true);
      else if (acc === "passed") toast("恢复成功且验收全部通过");
      else if (acc === "partial") toast("恢复完成；部分检查未运行或未执行，见验收结果", true);
      else toast("恢复完成但验收存在失败项，见结果", true);
      if (S.page === "history") loadHistory();
    } catch (err) {
      const message = err.message || "未知错误";
      S.portableRestoreResult = {
        status: "failed", package_id: "", scope_label: "", transfer_id: "",
        error: { code: err.code || "error", message: message },
        git: {}, snapshot: {}, acceptance: {}, warnings: [], limitations: [],
      };
      renderPortableRestoreResult();
      toast("恢复失败：" + message, true);
    } finally {
      S.portableRestoring = false;
      updatePortableButtons();
    }
  }

  async function portableAssocAction(action) {
    try {
      const data = await api("unified/portable-file-association", { action: action });
      renderPortableAssoc(data);
      if (action === "status") toast("已刷新文件关联状态");
      else if (action === "register") toast("已注册 .agentpassport 文件关联");
      else toast("已恢复/移除文件关联");
    } catch (err) {
      toast("文件关联操作失败：" + (err.message || "未知错误"), true);
    }
  }

  async function checkPortableInitialOpen() {
    if (S.portableInitialChecked) return;
    S.portableInitialChecked = true;
    try {
      const data = await api("unified/portable-initial-open", {});
      if (!data || !data.path) return;
      const banner = $("portable-initial-open");
      if (banner) {
        banner.classList.remove("hidden");
        banner.textContent = data.error
          ? "通过文件关联打开失败：" + data.path + " · " + (data.error.message || data.error.code || "")
          : "已通过文件关联打开交接包：" + data.path + "，已自动完成只读校验。";
      }
      if (data.inspect) {
        S.portableInspect = data.inspect;
        renderPortableInspect();
        $("portable-import-path").value = data.path;
        $("portable-import-status").textContent = "文件关联打开并校验通过：" + data.path;
        toast("已通过文件关联打开并校验交接包");
      } else if (data.error) {
        $("portable-import-status").textContent = "文件关联打开失败：" + (data.error.message || data.error.code || "");
        toast("文件关联打开失败", true);
      }
    } catch (_) {
      // Startup file association is optional; ignore failures without blocking page.
    }
  }

  function renderMigration() {
    initSwitchPage();
    initPortablePage();
    checkPortableInitialOpen();
    updateSelectionSummaries();
    const ov = S.overview;
    if (!ov) return;
    if ($("migration-sources")) $("migration-sources").innerHTML = (ov.sources || []).map((source) => {
      const cls = sourceStateClass(source.connection_state);
      return '<div class="row-item"><span class="status-dot-sm ' + cls + '"></span>' +
        '<div class="row-main"><div class="row-title"><b>' + esc(source.label) + "</b>" +
        '<span class="pill ' + cls + '">' + esc(source.state_label) + "</span></div>" +
        '<div class="row-meta">会话 ' + fmtNum(source.counts.sessions) + " · 消息 " + fmtNum(source.counts.messages) + "</div></div>" +
        '<div class="row-side"><button class="link-btn" type="button" data-goto="settings">管理</button></div></div>';
    }).join("");
  }

  function legacyFrameUrl(mode) {
    const base = (($("legacy-frame") || {}).dataset || {}).src || "/legacy";
    return base + "?embedded=1&mode=" + (mode === "receive" ? "receive" : "give");
  }

  function ensureLegacyFrame() {
    if (EMBEDDED_CONSOLE) {
      const card = $("legacy-compat-card");
      if (card) card.hidden = true;
      return;
    }
    const frame = $("legacy-frame");
    if (!frame) return;
    if (!S.legacyLoaded) {
      S.legacyLoaded = true;
      frame.addEventListener("load", () => {
        try {
          const doc = frame.contentDocument;
          if (!doc) return;
          const exit = doc.getElementById("btn-exit");
          if (exit) exit.style.display = "none";
          const banner = doc.getElementById("host-banner");
          if (banner) banner.style.display = "none";
        } catch (_) { /* same-origin expected; ignore */ }
      });
    }
    const mode = S.migrationView === "receive" ? "receive" : "give";
    if (frame.dataset.loadedMode !== mode || !frame.src) {
      frame.dataset.loadedMode = mode;
      frame.src = legacyFrameUrl(mode);
    }
  }

  function refreshLegacyFrame() {
    if (EMBEDDED_CONSOLE) return;
    S.legacyLoaded = true;
    const frame = $("legacy-frame");
    if (!frame) return;
    const mode = S.migrationView === "receive" ? "receive" : "give";
    frame.dataset.loadedMode = mode;
    frame.src = legacyFrameUrl(mode) + "&refresh=" + Date.now();
  }

  function renderHandoffImportStatus() {
    const container = $("handoff-import-status");
    if (!container) return;
    const jobs = (S.jobs || []).filter((job) => job.kind === "import_sessions").slice(0, 3);
    if (!jobs.length) {
      container.innerHTML = "";
      return;
    }
    container.innerHTML = jobs.map((job) => {
      const meta = jobStatusMeta(job.status);
      return '<div class="import-status-row"><span class="pill ' + meta.cls + '">' + esc(meta.label) + "</span>" +
        "<span>" + esc(job.message || job.label || "") + "</span><span class=\"spacer\"></span>" +
        '<span class="mono">' + esc(timeAgo(job.created_at)) + "</span></div>";
    }).join("");
  }

  function renderHandoff() {
    updateSelectionSummaries();
    if ($("btn-handoff-export")) $("btn-handoff-export").disabled = S.selected.size === 0;
    renderHandoffImportStatus();
  }

  function ensureHistoryView() {
    if (S.historyView) return S.historyView;
    if (!window.ATHistoryView) return null;
    const root = $("console-history-root");
    if (!root) return null;
    S.historyView = window.ATHistoryView.create({
      root: root,
      api: api,
      scrollEl: $("page-scroll"),
      onToast: toast,
      onBack: () => navigate("home"),
      onFillImport: (path) => {
        navigate("sessions", { importPath: path });
        if ($("import-hint")) $("import-hint").textContent = "已填入记录中的导入文件路径";
      },
    });
    return S.historyView;
  }

  async function loadHistory() {
    const view = ensureHistoryView();
    if (!view) {
      const root = $("console-history-root");
      if (root) root.innerHTML = '<div class="empty">交接记录视图未加载，请刷新页面重试。</div>';
      return;
    }
    if (S.historyLoading) return;
    S.historyLoading = true;
    try {
      await view.load();
      S.historyLoaded = true;
    } finally {
      S.historyLoading = false;
    }
  }

  function renderHistory() {
    if (!S.historyView) {
      ensureHistoryView();
    }
    if (S.historyView) S.historyView.render();
  }

  // ------------------------------------------------------------------
  // Shared actions
  // ------------------------------------------------------------------
  async function openFolder(path) {
    if (!path) return;
    try {
      await api("unified/open-folder", { path });
      toast("已打开目录");
    } catch (err) {
      toast("打开目录失败：" + err.message, true);
    }
  }

  async function exitApp() {
    if (!window.confirm("确定退出 AgentTransfer？")) return;
    try {
      await api("exit", {});
      toast("应用正在关闭");
    } catch (err) {
      toast("退出失败：" + err.message, true);
    }
  }

  // ------------------------------------------------------------------
  // Development memory (phase 23)
  // ------------------------------------------------------------------
  function memoryStatusLabel(status) {
    const labels = (S.memory && S.memory.status_labels) || {
      draft: "待确认", active: "当前有效", superseded: "已被替代",
      rejected: "已明确拒绝", conflicted: "存在冲突", unresolved: "尚未决定",
    };
    return labels[status] || status || "未知状态";
  }

  function memoryKindLabel(kind) {
    const labels = (S.memory && S.memory.kind_labels) || {};
    return labels[kind] || kind || "记忆";
  }

  function memoryStatusPill(status) {
    const cls = {
      active: "ok", draft: "neutral", superseded: "neutral",
      rejected: "bad", conflicted: "warn", unresolved: "info",
    }[status] || "neutral";
    return '<span class="pill ' + cls + '">' + esc(memoryStatusLabel(status)) + "</span>";
  }

  function memoryEvidenceHtml(item) {
    const evidence = item && Array.isArray(item.evidence) ? item.evidence : [];
    if (!evidence.length) return "";
    return '<div class="memory-evidence">' + evidence.map((ev) => {
      const role = ev.role === "user" ? "用户" : ev.role === "assistant" ? "AI" : (ev.role || "消息");
      const jump = ev.session_id
        ? '<button class="link-btn" type="button" data-memory-evidence-session="' + esc(ev.session_id) +
          '" data-memory-evidence-message="' + esc(ev.message_id || "") +
          '" data-memory-evidence-seq="' + esc(ev.seq == null ? "" : ev.seq) + '">查看依据</button>'
        : '<span class="hint">缺少消息定位</span>';
      return '<div class="memory-evidence-row">' + (ev.source ? sourceBadge(ev.source) : "") +
        '<div class="memory-evidence-quote"><b>' + esc(role) + " #" + esc(ev.seq == null ? "—" : ev.seq) +
        "</b>：" + esc(ev.quote || "") + "</div>" + jump + "</div>";
    }).join("") + "</div>";
  }

  function memoryActionsHtml(entity, item) {
    const buttons = [];
    const add = (status, label, primary) => {
      buttons.push(
        '<button class="btn ' + (primary ? "primary" : "ghost") + ' small" type="button" data-memory-update-id="' +
        esc(item.id) + '" data-memory-entity="' + esc(entity) + '" data-memory-status="' + esc(status) + '">' +
        esc(label) + "</button>"
      );
    };
    if (item.status !== "active") add("active", "确认生效", true);
    if (item.status !== "rejected") add("rejected", "拒绝", false);
    if (item.status !== "unresolved") add("unresolved", "标记未决", false);
    if (item.status !== "draft") add("draft", "标为待确认", false);
    buttons.push(
      '<button class="btn ghost small" type="button" data-memory-edit-id="' + esc(item.id) +
      '" data-memory-entity="' + esc(entity) + '">编辑</button>'
    );
    return '<div class="memory-actions">' + buttons.join("") + "</div>";
  }

  function renderMemoryRequirement(item) {
    const meta = item.metadata || {};
    const details = [];
    const topic = meta.topic_text || (
      item.topic_key && !String(item.topic_key).startsWith("issue:")
        ? String(item.topic_key).replace(/^req:/, "") : ""
    );
    if (topic) details.push("主题：" + topic);
    if (meta.value_key && !String(meta.value_key).startsWith("text:")) details.push("取值：" + meta.value_key);
    if (item.source) details.push("来源：" + sourceLabel(item.source));
    if (meta.user_locked) details.push("已人工处理");
    let chain = "";
    if (item.superseded_by) {
      chain += '<div class="memory-sub">已被 <code>' + esc(shortSha(item.superseded_by, 14)) + "</code> 替代</div>";
    }
    if (item.supersedes) {
      chain += '<div class="memory-sub">替代了 <code>' + esc(shortSha(item.supersedes, 14)) + "</code></div>";
    }
    if (item.rejected_by) {
      chain += '<div class="memory-sub">拒绝者：' + esc(item.rejected_by) + "</div>";
    }
    return '<div class="memory-item status-' + esc(item.status) + '" data-memory-id="' + esc(item.id) + '">' +
      '<div class="memory-item-head">' + memoryStatusPill(item.status) +
      '<span class="pill neutral">' + esc(item.kind_label || memoryKindLabel(item.kind)) + "</span>" +
      (item.source ? sourceBadge(item.source) : "") +
      '<span class="spacer"></span><span class="hint">' + esc(timeAgo(item.updated_at || item.created_at)) + "</span></div>" +
      '<div class="memory-item-text">' + esc(item.content || "") + "</div>" +
      (item.rationale ? '<div class="memory-sub">理由：' + esc(item.rationale) + "</div>" : "") +
      (details.length ? '<div class="memory-sub">' + esc(details.join(" · ")) + "</div>" : "") +
      chain +
      memoryActionsHtml("requirement", item) +
      memoryEvidenceHtml(item) +
      "</div>";
  }

  function visibleMemoryRequirements() {
    const all = (S.memory && S.memory.requirements) || [];
    const filters = S.memoryFilters || {};
    const query = String(filters.query || "").toLowerCase();
    return all.filter((item) => {
      if (filters.status && item.status !== filters.status) return false;
      if (filters.kind && item.kind !== filters.kind) return false;
      if (query) {
        const meta = item.metadata || {};
        const hay = [item.content, item.rationale, meta.topic_text, meta.value_key, item.topic_key, item.id]
          .filter(Boolean).join(" ").toLowerCase();
        if (!hay.includes(query)) return false;
      }
      return true;
    });
  }

  function renderMemoryRequirements() {
    const all = (S.memory && S.memory.requirements) || [];
    const filtered = visibleMemoryRequirements();
    const node = $("memory-requirements");
    if (!node) return;
    $("memory-requirements-count").textContent = all.length
      ? ("显示 " + fmtNum(filtered.length) + " / 共 " + fmtNum(all.length) + " 条" + (filtered.length > 200 ? "（仅渲染前 200 条）" : ""))
      : "0 条";
    if (!filtered.length) {
      node.innerHTML = all.length
        ? '<div class="empty">当前筛选条件下没有匹配的需求记忆。</div>'
        : '<div class="empty">尚未提取开发记忆。点击右上角“提取开发记忆”，从真实会话中按规则提取草稿。</div>';
      return;
    }
    node.innerHTML = filtered.slice(0, 200).map(renderMemoryRequirement).join("");
  }

  function renderMemoryDecisions() {
    const decisions = (S.memory && S.memory.decisions) || [];
    const node = $("memory-decisions");
    $("memory-decisions-count").textContent = decisions.length + " 条决策";
    if (!decisions.length) {
      node.innerHTML = '<div class="empty">暂无决策记录。用户明确决定或 AI 建议采用方案时会出现在时间线中。</div>';
      return;
    }
    node.innerHTML = decisions.map((dec) => {
      const rationale = dec.rationale ? '<div class="memory-sub">理由：' + esc(dec.rationale) + "</div>" : "";
      const source = dec.source ? sourceBadge(dec.source) : "";
      return '<div class="timeline-item status-' + esc(dec.status) + '" data-decision-id="' + esc(dec.id) + '">' +
        '<div class="timeline-dot"></div><div class="timeline-body">' +
        '<div class="memory-item-head">' + memoryStatusPill(dec.status) + source +
        '<span class="spacer"></span><span class="hint">#' + esc((dec.timeline_index || 0) + 1) + " · " +
        esc(fmtTime(dec.decided_at || dec.created_at)) + "</span></div>" +
        '<div class="memory-item-text">' + esc(dec.statement || "") + "</div>" +
        (dec.title && dec.title !== dec.statement ? '<div class="memory-sub">主题：' + esc(dec.title) + "</div>" : "") +
        rationale +
        memoryActionsHtml("decision", dec) +
        memoryEvidenceHtml(dec) +
        "</div></div>";
    }).join("");
  }

  function renderMemoryTasks() {
    const tasks = (S.memory && S.memory.tasks) || [];
    const node = $("memory-tasks");
    $("memory-tasks-count").textContent = tasks.length + " 条任务草稿";
    if (!tasks.length) {
      node.innerHTML = '<div class="empty">暂无任务草稿。</div>';
      return;
    }
    node.innerHTML = tasks.slice(0, 100).map((task) => {
      const kindLabel = task.task_kind === "current" ? "当前任务" : task.task_kind === "next" ? "下一步" : "历史任务";
      return '<div class="memory-item status-' + esc(task.status) + '" data-task-id="' + esc(task.id) + '">' +
        '<div class="memory-item-head"><span class="pill neutral">' + esc(kindLabel) + "</span>" +
        (task.source ? sourceBadge(task.source) : "") +
        '<span class="spacer"></span><span class="hint">' + esc(timeAgo(task.updated_at || task.created_at)) + "</span></div>" +
        '<div class="memory-item-text">' + esc(task.title || "") + "</div>" +
        '<div class="memory-sub">任务草稿，需用户确认后使用</div>' +
        memoryActionsHtml("task", task) +
        memoryEvidenceHtml(task) +
        "</div>";
    }).join("");
  }

  function findMemoryItemAny(id) {
    if (!S.memory) return null;
    for (const [entity, key] of [["requirement", "requirements"], ["decision", "decisions"], ["task", "tasks"]]) {
      const found = (S.memory[key] || []).find((item) => item.id === id);
      if (found) return { entity, item: found };
    }
    return null;
  }

  function renderMemoryConflicts() {
    const conflicts = (S.memory && S.memory.conflicts) || [];
    const panel = $("memory-conflicts-panel");
    const node = $("memory-conflicts");
    const openCount = conflicts.filter((c) => c.status === "open").length;
    $("memory-conflict-count").textContent = conflicts.length
      ? ("未处理 " + openCount + " / 共 " + conflicts.length + " 项")
      : "";
    panel.hidden = !conflicts.length;
    if (!conflicts.length) {
      node.innerHTML = "";
      return;
    }
    node.innerHTML = conflicts.map((conflict) => {
      const isOpen = conflict.status === "open";
      const candidates = [];
      (conflict.requirement_ids || []).forEach((id) => {
        const found = findMemoryItemAny(id);
        if (found) candidates.push(found);
      });
      (conflict.decision_ids || []).forEach((id) => {
        const found = findMemoryItemAny(id);
        if (found) candidates.push(found);
      });
      const candidateHtml = candidates.map(({ entity, item }) => {
        const text = entity === "decision" ? item.statement : item.content;
        const label = entity === "decision" ? "决策" : (item.kind_label || memoryKindLabel(item.kind));
        const choose = isOpen
          ? '<div class="memory-actions"><button class="btn primary small" type="button" data-memory-resolve-conflict="' +
            esc(conflict.id) + '" data-memory-chosen="' + esc(item.id) + '">采用此项为当前有效</button></div>'
          : "";
        return '<div class="memory-conflict-item">' +
          '<div class="memory-item-head">' + memoryStatusPill(item.status) +
          '<span class="pill neutral">' + esc(label) + "</span>" +
          (item.source ? sourceBadge(item.source) : "") + "</div>" +
          '<div class="memory-item-text">' + esc(text || "") + "</div>" +
          choose + memoryEvidenceHtml(item) + "</div>";
      }).join("");
      const resolvedActions = isOpen
        ? '<div class="memory-actions"><button class="btn ghost small" type="button" data-memory-conflict-unresolved="' +
          esc(conflict.id) + '">保持未决（标记为尚未决定）</button></div>'
        : "";
      return '<div class="memory-conflict" data-conflict-id="' + esc(conflict.id) + '">' +
        '<div class="memory-item-head">' +
        (isOpen ? '<span class="pill warn">存在冲突</span>' : '<span class="pill ok">已处理</span>') +
        "<b>" + esc(conflict.summary || "") + "</b>" +
        '<span class="spacer"></span><span class="hint">' + esc(fmtTime(conflict.updated_at || conflict.created_at)) + "</span></div>" +
        (conflict.resolution ? '<div class="memory-sub">处理结果：' + esc(conflict.resolution) + "</div>" : "") +
        candidateHtml + resolvedActions + "</div>";
    }).join("");
  }

  function renderMemoryStats() {
    const counts = (S.memory && S.memory.counts) || {};
    const reqBy = counts.requirements_by_status || {};
    const decBy = counts.decisions_by_status || {};
    const confBy = counts.conflicts_by_status || {};
    const openConflicts = confBy.open != null ? confBy.open : (counts.open_conflicts || 0);
    const cards = [
      ["需求 / 约束 / 未决", fmtNum(counts.requirements || 0),
        "当前有效 " + fmtNum(reqBy.active || 0) + " · 待确认 " + fmtNum(reqBy.draft || 0) +
        " · 未决 " + fmtNum(reqBy.unresolved || 0)],
      ["冲突 / 已拒绝需求", fmtNum(openConflicts) + " / " + fmtNum(reqBy.rejected || 0),
        "未处理冲突 / 已明确拒绝需求"],
      ["决策时间线", fmtNum(counts.decisions || 0),
        "当前有效 " + fmtNum(decBy.active || 0) + " · 已拒绝 " + fmtNum(decBy.rejected || 0)],
      ["原文证据", fmtNum(counts.evidence || 0),
        "任务草稿 " + fmtNum(counts.tasks || 0) + " 条 · 人工修订 " + fmtNum(counts.revisions || 0) + " 次"],
    ];
    $("memory-stats").innerHTML = cards.map(([label, value, sub]) => (
      '<div class="stat-card"><div class="stat-label">' + esc(label) +
      '</div><div class="stat-value">' + esc(value) +
      '</div><div class="stat-sub">' + esc(sub) + "</div></div>"
    )).join("");
  }

  function renderMemoryExtractionSummary() {
    const node = $("memory-extraction-summary");
    if (!node) return;
    const extractions = (S.memory && S.memory.extractions) || [];
    const ext = extractions[0];
    if (!ext) {
      node.hidden = true;
      node.innerHTML = "";
      $("memory-extract-hint").textContent = "尚未提取开发记忆";
      return;
    }
    const merge = (ext.summary && ext.summary.merge) || {};
    const names = { requirements: "需求/约束", decisions: "决策", tasks: "任务", conflicts: "冲突" };
    const parts = ["requirements", "decisions", "tasks", "conflicts"].map((key) => {
      const info = merge[key] || {};
      return names[key] + " 新建 " + (info.created || 0) + " / 更新 " + (info.updated || 0) +
        " / 保留人工修改 " + (info.preserved_locked || 0);
    });
    const limits = (ext.limitations || []).filter(Boolean);
    node.hidden = false;
    node.innerHTML = "<b>最近一次提取：</b>" + esc(fmtTime(ext.updated_at)) +
      ' · 规则 <code>' + esc(ext.rules_version || "—") + "</code> · 范围 " + esc(ext.scope_key || "—") +
      '<div class="hint" style="margin-top:4px">' + esc(parts.join("；")) + "</div>" +
      (limits.length ? '<div class="hint">限制：' + esc(limits.join("；")) + "</div>" : "");
    $("memory-extract-hint").textContent = "最近提取 " + timeAgo(ext.updated_at);
  }

  function renderMemorySelectors() {
    const data = S.memory || {};
    const projects = data.projects || [];
    const projectSel = $("memory-project-select");
    const known = projects.some((p) => p.id === S.memoryProjectId);
    projectSel.innerHTML = '<option value="">全部项目</option>' + projects.map((project) => (
      '<option value="' + esc(project.id) + '">' + esc(project.name || project.id) +
      (project.session_count ? "（" + fmtNum(project.session_count) + " 会话）" : "") + "</option>"
    )).join("") + ((S.memoryProjectId && !known)
      ? '<option value="' + esc(S.memoryProjectId) + '">' + esc(S.memoryProjectId) + "</option>" : "");
    projectSel.value = S.memoryProjectId || "";

    const statuses = data.statuses || Object.keys(memoryStatusLabelFallback());
    const labels = data.status_labels || memoryStatusLabelFallback();
    const statusSel = $("memory-status-filter");
    statusSel.innerHTML = '<option value="">全部状态</option>' + statuses.map((status) => (
      '<option value="' + esc(status) + '">' + esc(labels[status] || status) + "</option>"
    )).join("");
    statusSel.value = S.memoryFilters.status || "";

    const kinds = data.kinds || ["requirement", "constraint", "issue"];
    const kindLabels = data.kind_labels || { requirement: "需求", constraint: "约束", issue: "未决问题" };
    const kindSel = $("memory-kind-filter");
    kindSel.innerHTML = '<option value="">全部类型</option>' + kinds.map((kind) => (
      '<option value="' + esc(kind) + '">' + esc(kindLabels[kind] || kind) + "</option>"
    )).join("");
    kindSel.value = S.memoryFilters.kind || "";

    const editStatus = $("memory-edit-status");
    editStatus.innerHTML = statuses.map((status) => (
      '<option value="' + esc(status) + '">' + esc(labels[status] || status) + "（" + esc(status) + "）</option>"
    )).join("");
  }

  function memoryStatusLabelFallback() {
    return {
      draft: "待确认", active: "当前有效", superseded: "已被替代",
      rejected: "已明确拒绝", conflicted: "存在冲突", unresolved: "尚未决定",
    };
  }

  function renderMemory() {
    if (!S.memory) return;
    renderMemorySelectors();
    renderMemoryStats();
    renderMemoryExtractionSummary();
    renderMemoryConflicts();
    renderMemoryRequirements();
    renderMemoryDecisions();
    renderMemoryTasks();
    if (S.memoryContext) renderMemoryContext();
  }

  function renderMemoryContext() {
    const data = S.memoryContext;
    const node = $("context-preview-text");
    if (!data || !node) return;
    $("context-mode-pill").textContent = data.mode_label || "上下文";
    const estimation = data.estimation || {};
    $("context-mode-desc").textContent = (data.mode_description || "") +
      (estimation.description ? " 估算方式：" + estimation.description : "");
    const stats = data.stats || {};
    const chips = [];
    chips.push('<span class="context-stat"><b>' + fmtNum(stats.estimated_tokens) + "</b>预计 Token（估算）</span>");
    chips.push('<span class="context-stat"><b>' + fmtNum(stats.chars) + "</b>字符</span>");
    chips.push('<span class="context-stat"><b>' + fmtNum(stats.message_count) + " / " + fmtNum(stats.total_message_count) + "</b>消息</span>");
    chips.push('<span class="context-stat"><b>' + fmtNum(stats.requirement_count) + "</b>记忆项</span>");
    chips.push('<span class="context-stat"><b>' + fmtNum(stats.decision_count) + "</b>决策</span>");
    chips.push('<span class="context-stat"><b>' + fmtNum(stats.task_count) + "</b>任务</span>");
    if (data.max_tokens != null) {
      if (data.within_budget) {
        chips.push('<span class="context-stat ok"><b>预算内</b> ≤ ' + fmtNum(data.max_tokens) + " tokens</span>");
      } else {
        chips.push('<span class="context-stat bad"><b>超出预算</b> &gt; ' + fmtNum(data.max_tokens) + " tokens</span>");
      }
    } else {
      chips.push('<span class="context-stat">未设置 Token 预算</span>');
    }
    if (data.truncated) chips.push('<span class="context-stat warn"><b>已截断</b>按预算省略低优先级内容</span>');
    $("context-stats").innerHTML = chips.join("");
    const sections = data.sections || [];
    $("context-sections").innerHTML = sections.map((section) => (
      '<span class="context-section-chip">' + esc(section.name) + " · " +
      esc(section.count) + " 项 · 约 " + fmtNum(section.estimated_tokens) + " tokens</span>"
    )).join("");
    const limitLabels = {
      archive_exceeds_budget_not_truncated: "完整归档超过预算，但按归档模式要求不截断。",
      active_memory_exceeds_budget: "关键记忆本身已超过当前 Token 预算，请提高预算或改用精简模式。",
      no_messages_in_scope: "当前范围内没有可获取的消息。",
      no_memory_items_extracted: "尚未提取开发记忆，预览中只有上下文框架。",
    };
    const limitations = (data.limitations || []).map((code) => limitLabels[code] || code);
    const notes = data.notes || [];
    const combined = limitations.concat(notes);
    $("context-limitations").textContent = combined.length
      ? ("限制与说明：" + combined.join(" "))
      : "未截断，按完整内容展示。";
    node.textContent = data.text || "";
  }

  async function previewMemoryContext(silent) {
    const btn = $("btn-context-preview");
    if (S.memoryContextLoading) return;
    const mode = ($("context-mode") && $("context-mode").value) || "standard";
    const maxRaw = ($("context-max-tokens") && $("context-max-tokens").value || "").trim();
    let maxTokens = null;
    if (maxRaw) {
      const parsed = Number(maxRaw);
      if (!Number.isInteger(parsed) || parsed <= 0) {
        toast("Token 预算必须是正整数，或留空表示不限", true);
        return;
      }
      maxTokens = parsed;
    }
    const recentRaw = ($("context-recent") && $("context-recent").value || "").trim();
    let recentMessages = 20;
    if (recentRaw !== "") {
      const parsed = Number(recentRaw);
      if (!Number.isInteger(parsed) || parsed < 0) {
        toast("近期消息数必须是非负整数", true);
        return;
      }
      recentMessages = parsed;
    }
    S.memoryContextLoading = true;
    if (!silent && btn) {
      btn.disabled = true;
      btn.textContent = "生成中…";
    }
    try {
      const data = await api("unified/memory-context", {
        mode,
        project_id: S.memoryProjectId || "",
        max_tokens: maxTokens,
        recent_messages: recentMessages,
      });
      S.memoryContext = data;
      renderMemoryContext();
    } catch (err) {
      if (!silent) toast("生成上下文预览失败：" + err.message, true);
    } finally {
      S.memoryContextLoading = false;
      if (!silent && btn) {
        btn.disabled = false;
        btn.textContent = "生成上下文预览";
      }
    }
  }

  async function loadMemory(options) {
    options = options || {};
    try {
      const data = await api("unified/memory", { project_id: S.memoryProjectId || "" });
      if (!S.memoryProjectInitialized) {
        S.memoryProjectInitialized = true;
        if (!S.memoryProjectId && (data.projects || []).length) {
          S.memoryProjectId = data.projects[0].id;
          S.memory = await api("unified/memory", { project_id: S.memoryProjectId });
          renderMemory();
          if (!options.skipContext) await previewMemoryContext(true);
          return;
        }
      }
      S.memory = data;
      renderMemory();
      if (!options.skipContext) await previewMemoryContext(true);
    } catch (err) {
      const node = $("memory-requirements");
      if (node) node.innerHTML = '<div class="warn-line">读取开发记忆失败：' + esc(err.message) + "</div>";
      toast("读取开发记忆失败：" + err.message, true);
    }
  }

  async function extractMemory() {
    if (S.memoryExtracting) return;
    const btn = $("btn-memory-extract");
    S.memoryExtracting = true;
    btn.disabled = true;
    btn.textContent = "提取中…";
    try {
      const body = {};
      if (S.memoryProjectId) body.project_id = S.memoryProjectId;
      const report = await api("unified/memory-extract", body);
      S.lastMemoryReport = report;
      const merge = report.merge || {};
      const req = merge.requirements || {};
      const dec = merge.decisions || {};
      const conf = merge.conflicts || {};
      toast("提取完成：需求 " + (req.created || 0) + " 新建 / " + (req.updated || 0) +
        " 更新，决策 " + (dec.created || 0) + " 新建，冲突 " + (conf.created || 0) + " 项");
      await loadMemory();
    } catch (err) {
      toast("提取开发记忆失败：" + err.message, true);
    } finally {
      S.memoryExtracting = false;
      btn.disabled = false;
      btn.textContent = "提取开发记忆";
    }
  }

  async function updateMemoryStatus(entity, id, status) {
    if (!id || !status) return;
    try {
      await api("unified/memory-update", { entity_type: entity, id, patch: { status } });
      toast("状态已更新：" + memoryStatusLabel(status));
      await loadMemory();
    } catch (err) {
      toast("更新开发记忆失败：" + err.message, true);
    }
  }

  async function resolveMemoryConflict(conflictId, chosenId, resolution) {
    if (!conflictId) return;
    const body = { conflict_id: conflictId };
    if (chosenId) body.chosen_id = chosenId;
    if (resolution) body.resolution = resolution;
    try {
      await api("unified/memory-resolve-conflict", body);
      toast(chosenId ? "已采用所选记忆为当前有效" : "冲突已标记为未决");
      await loadMemory();
    } catch (err) {
      toast("处理冲突失败：" + err.message, true);
    }
  }

  function findMemoryItemForEdit(entity, id) {
    if (!S.memory) return null;
    const list = entity === "requirement" ? S.memory.requirements
      : entity === "decision" ? S.memory.decisions : S.memory.tasks;
    return (list || []).find((item) => item.id === id) || null;
  }

  function openMemoryEdit(entity, id) {
    const item = findMemoryItemForEdit(entity, id);
    if (!item) {
      toast("找不到要编辑的记忆条目", true);
      return;
    }
    S.memoryEdit = { entity, id };
    $("memory-edit-title").textContent = entity === "requirement" ? "编辑需求 / 约束 / 未决问题"
      : entity === "decision" ? "编辑决策" : "编辑任务草稿";
    $("memory-edit-meta").textContent = "ID " + item.id +
      (item.source ? " · 来源 " + sourceLabel(item.source) : "") +
      " · 保存后写入修订记录，原始证据保留不变";
    $("memory-edit-content").value = entity === "requirement" ? (item.content || "")
      : entity === "decision" ? (item.statement || "") : (item.title || "");
    $("memory-edit-status").value = item.status || "draft";
    $("memory-edit-rationale").value = item.rationale || "";
    $("memory-edit-rationale-wrap").hidden = entity === "task";
    $("memory-edit-error").hidden = true;
    $("memory-edit-error").textContent = "";
    $("memory-edit-modal").hidden = false;
    $("memory-edit-content").focus();
  }

  function closeMemoryEdit() {
    $("memory-edit-modal").hidden = true;
    S.memoryEdit = null;
  }

  async function saveMemoryEdit() {
    if (!S.memoryEdit) return;
    const { entity, id } = S.memoryEdit;
    const content = $("memory-edit-content").value.trim();
    const errorNode = $("memory-edit-error");
    if (!content) {
      errorNode.textContent = "内容不能为空。";
      errorNode.hidden = false;
      return;
    }
    const status = $("memory-edit-status").value || "draft";
    const rationale = $("memory-edit-rationale").value.trim();
    const patch = { status };
    if (entity === "requirement") {
      patch.content = content;
      patch.rationale = rationale;
    } else if (entity === "decision") {
      patch.statement = content;
      patch.rationale = rationale;
    } else {
      patch.title = content;
    }
    const saveBtn = $("btn-memory-edit-save");
    saveBtn.disabled = true;
    try {
      await api("unified/memory-update", { entity_type: entity, id, patch });
      closeMemoryEdit();
      toast("修改已保存并写入修订记录");
      await loadMemory();
    } catch (err) {
      errorNode.textContent = "保存失败：" + err.message;
      errorNode.hidden = false;
    } finally {
      saveBtn.disabled = false;
    }
  }

  // ------------------------------------------------------------------
  // Event binding
  // ------------------------------------------------------------------
  function bindEvents() {
    document.addEventListener("click", (event) => {
      const target = event.target.closest("button, [data-copy], [data-open-folder]");
      if (!target) return;

      const copyValue = target.getAttribute("data-copy");
      if (copyValue !== null) {
        event.preventDefault();
        copyText(copyValue, "路径");
        return;
      }
      const folderPath = target.getAttribute("data-open-folder");
      if (folderPath !== null) {
        event.preventDefault();
        openFolder(folderPath);
        return;
      }
      if (target.dataset.pickSessionProject) {
        event.preventDefault();
        pickSessionProjectPath();
        return;
      }
      if (target.dataset.linkSessionProject) {
        event.preventDefault();
        linkSessionProject(target.dataset.linkSessionProject);
        return;
      }
      if (target.dataset.configRollback) {
        event.preventDefault();
        runReliabilityAction(
          "rollback",
          "unified/config-rollback",
          { backup_id: target.dataset.configRollback },
          "配置回滚完成"
        );
        return;
      }
      if (target.dataset.dbRestore) {
        event.preventDefault();
        runReliabilityAction(
          "db_restore",
          "unified/db-restore",
          { backup_path: target.dataset.dbRestore },
          "本地记录已恢复"
        );
        return;
      }
      if (target.dataset.memoryEvidenceSession) {
        navigate("sessions", {
          sessionId: target.dataset.memoryEvidenceSession,
          highlightMessageId: target.dataset.memoryEvidenceMessage || "",
        });
        return;
      }
      if (target.dataset.memoryUpdateId) {
        updateMemoryStatus(
          target.dataset.memoryEntity || "requirement",
          target.dataset.memoryUpdateId,
          target.dataset.memoryStatus || ""
        );
        return;
      }
      if (target.dataset.memoryEditId) {
        openMemoryEdit(target.dataset.memoryEntity || "requirement", target.dataset.memoryEditId);
        return;
      }
      if (target.dataset.memoryResolveConflict) {
        resolveMemoryConflict(target.dataset.memoryResolveConflict, target.dataset.memoryChosen || "", "");
        return;
      }
      if (target.dataset.memoryConflictUnresolved) {
        resolveMemoryConflict(target.dataset.memoryConflictUnresolved, "", "unresolved");
        return;
      }
      if (target.dataset.cancelJob) {
        cancelJob(target.dataset.cancelJob);
        return;
      }
      if (target.dataset.retryJob) {
        retryJob(target.dataset.retryJob);
        return;
      }
      if (target.dataset.sourceAction) {
        handleSourceAction(target.dataset.source, target.dataset.sourceAction);
        return;
      }
      if (target.dataset.page) {
        const wanted = target.dataset.page;
        if (wanted === S.page && !(wanted === "sessions" && S.sessionView === "projects")) return;
        navigate(wanted);
        return;
      }
      if (target.dataset.goto) {
        navigate(target.dataset.goto);
        return;
      }
      if (target.dataset.openTaskDrawer) {
        openTaskDrawer();
        return;
      }
      if (target.dataset.projectDetail) {
        navigate("projects", { projectId: target.dataset.projectDetail });
        return;
      }
      if (target.dataset.openProjectSessions) {
        navigate("sessions", { project_id: target.dataset.openProjectSessions });
        return;
      }
      if (target.dataset.projectOpen) {
        openProjectDetail(target.dataset.projectOpen);
        return;
      }
      if (target.dataset.exportOne) {
        openExportModal([target.dataset.exportOne]);
        return;
      }
      if (target.dataset.fillImport) {
        navigate("sessions", { importPath: target.dataset.fillImport });
        if ($("import-hint")) $("import-hint").textContent = "已填入记录中的导入文件路径";
        return;
      }
      if (target.dataset.hitSession) {
        openSession(target.dataset.hitSession, target.dataset.hitMessage || "");
        return;
      }
      if (target.dataset.openSession) {
        if (S.page !== "sessions") {
          navigate("sessions", { sessionId: target.dataset.openSession });
        } else {
          openSession(target.dataset.openSession, "");
        }
        return;
      }
    });

    document.addEventListener("change", (event) => {
      const target = event.target;
      if (target.matches("input[data-select-session]")) {
        updateSelectedFromInput(target.dataset.selectSession, target.checked);
        return;
      }
      if (target.id === "session-select-all") {
        const visible = visibleSessions();
        visible.forEach((session) => {
          if (target.checked) {
            S.selected.add(session.id);
            S.selectionInfo.set(session.id, {
              title: session.title || session.source_session_id || "未命名会话",
              source: session.source,
              messages: Number(session.message_count || 0),
            });
          } else {
            S.selected.delete(session.id);
          }
        });
        renderSessions();
        return;
      }
      if (target.id === "session-include-tools") {
        S.includeTools = target.checked;
        if (S.activeSessionId) openSession(S.activeSessionId, S.highlightMessageId);
        return;
      }
      if (target.id === "session-source-filter") {
        S.sessionFilters.source = target.value;
        loadSessions().then(() => { if (S.sessionQuery.trim()) runSessionSearch(); });
        return;
      }
      if (target.id === "session-project-filter") {
        S.sessionFilters.project_id = target.value;
        loadSessions().then(() => { if (S.sessionQuery.trim()) runSessionSearch(); });
        return;
      }
      if (target.id === "project-source-filter") {
        S.projectSource = target.value;
        renderProjects();
      }
      if (target.id === "memory-project-select") {
        S.memoryProjectId = target.value || "";
        S.memoryContext = null;
        loadMemory();
        return;
      }
      if (target.id === "memory-status-filter") {
        S.memoryFilters.status = target.value || "";
        renderMemoryRequirements();
        return;
      }
      if (target.id === "memory-kind-filter") {
        S.memoryFilters.kind = target.value || "";
        renderMemoryRequirements();
        return;
      }
      if (target.id === "context-mode") {
        previewMemoryContext(false);
      }
    });

    $("btn-global-search").addEventListener("click", () => {
      const query = $("global-search").value.trim();
      navigate("sessions", { query });
    });
    $("global-search").addEventListener("keydown", (event) => {
      if (event.key === "Enter") {
        event.preventDefault();
        const query = $("global-search").value.trim();
        navigate("sessions", { query });
      }
    });

    $("btn-guide-refresh").addEventListener("click", () => {
      S.guide = null;
      $("guide-result").textContent = "";
      loadGuide(true);
    });
    $("btn-guide-preview").addEventListener("click", guidePreview);
    $("btn-guide-connect").addEventListener("click", guideConnect);
    $("guide-connected").addEventListener("click", (event) => {
      const target = event.target.closest("[data-guide-disconnect]");
      if (!target) return;
      event.preventDefault();
      guideDisconnect(target.dataset.guideDisconnect);
    });

    $("btn-scan-top").addEventListener("click", () => startScan({}));
    $("btn-home-scan").addEventListener("click", () => startScan({}));
    $("btn-home-empty-scan").addEventListener("click", () => startScan({}));
    $("btn-projects-scan").addEventListener("click", () => startScan({}));
    $("btn-sessions-scan").addEventListener("click", () => startScan({}));
    $("btn-settings-scan").addEventListener("click", () => startScan({}));
    $("btn-sessions-import").addEventListener("click", () => {
      if (S.page !== "sessions" || S.sessionView !== "sessions") {
        navigate("sessions", { importPath: $("import-path") ? $("import-path").value : "" });
      } else {
        setImportPanel(!S.importPanelOpen);
        if (S.importPanelOpen && $("import-path")) $("import-path").focus();
      }
    });
    if ($("btn-session-import-toggle")) {
      $("btn-session-import-toggle").addEventListener("click", () => {
        setImportPanel(!S.importPanelOpen);
        if (S.importPanelOpen && $("import-path")) $("import-path").focus();
      });
    }
    if ($("session-view-tabs")) {
      $("session-view-tabs").addEventListener("click", (event) => {
        const tab = event.target.closest("[data-session-view]");
        if (!tab) return;
        const view = tab.dataset.sessionView === "projects" ? "projects" : "sessions";
        if (view === S.sessionView) return;
        if (view === "projects") navigate("projects", {});
        else navigate("sessions", {});
      });
    }
    $("btn-exit").addEventListener("click", exitApp);

    $("btn-open-tasks").addEventListener("click", () => {
      if ($("task-drawer").hidden) openTaskDrawer();
      else closeTaskDrawer();
    });
    $("btn-home-open-tasks").addEventListener("click", openTaskDrawer);
    $("btn-close-tasks").addEventListener("click", closeTaskDrawer);

    $("project-search").addEventListener("input", (event) => {
      S.projectQuery = event.target.value;
      renderProjects();
    });

    $("session-search").addEventListener("input", (event) => {
      S.sessionQuery = event.target.value.trim();
      renderSessions();
      scheduleSessionSearch();
    });
    $("session-search").addEventListener("keydown", (event) => {
      if (event.key === "Enter") {
        event.preventDefault();
        clearTimeout(S.searchTimer);
        S.sessionQuery = $("session-search").value.trim();
        runSessionSearch();
      }
    });
    $("btn-session-search").addEventListener("click", () => {
      clearTimeout(S.searchTimer);
      S.sessionQuery = $("session-search").value.trim();
      runSessionSearch();
    });
    $("btn-session-clear-filter").addEventListener("click", () => {
      S.sessionQuery = "";
      S.sessionFilters = { source: "", project_id: "" };
      S.sessionHits = [];
      S.sessionSearchError = "";
      $("session-search").value = "";
      $("session-source-filter").value = "";
      $("session-project-filter").value = "";
      loadSessions().then(() => { renderSearchResults(); });
    });
    $("btn-clear-selection").addEventListener("click", () => {
      S.selected.clear();
      renderSessions();
    });
    $("btn-export-selected").addEventListener("click", () => openExportModal());
    if ($("btn-migration-export")) $("btn-migration-export").addEventListener("click", () => openExportModal());
    if ($("btn-handoff-export")) $("btn-handoff-export").addEventListener("click", () => openExportModal());

    $("switch-project").addEventListener("change", (event) => reloadSwitchForProject(event.target.value));
    $("switch-source").addEventListener("change", (event) => {
      S.switchSource = event.target.value;
      S.switchSelected.clear();
      S.switchPreview = null;
      renderSwitchPreview();
      renderSwitchTargets();
      renderSwitchSessions(true);
      updateSwitchNotes();
    });
    $("switch-target").addEventListener("change", (event) => {
      S.switchTarget = event.target.value;
      S.switchPreview = null;
      renderSwitchPreview();
      renderSwitchTargets();
      updateSwitchNotes();
    });
    $("switch-context-mode").addEventListener("change", (event) => {
      S.switchContextMode = event.target.value;
    });
    $("switch-max-tokens").addEventListener("input", (event) => {
      S.switchMaxTokens = event.target.value.trim();
    });
    $("switch-execute-native").addEventListener("change", (event) => {
      S.switchExecuteNative = event.target.checked;
      S.switchPreview = null;
      renderSwitchPreview();
    });
    $("switch-arm-hooks").addEventListener("change", (event) => {
      S.switchArmHooks = event.target.checked;
    });
    $("switch-sessions").addEventListener("change", (event) => {
      const cb = event.target.closest("input[data-switch-session]");
      if (!cb) return;
      if (cb.checked) S.switchSelected.add(cb.dataset.switchSession);
      else S.switchSelected.delete(cb.dataset.switchSession);
      $("switch-session-summary").textContent = "来源 " + switchToolLabel(S.switchSource) +
        " 共 " + switchSessionMap().length + " 个会话，已选 " + S.switchSelected.size + " 个";
      updateSwitchButtons();
    });
    $("btn-switch-preview").addEventListener("click", previewSwitch);
    $("btn-switch-run").addEventListener("click", runSwitchAction);

    $("portable-project").addEventListener("change", (event) => reloadPortableForProject(event.target.value));
    $("portable-source").addEventListener("change", (event) => {
      S.portableSource = event.target.value;
      S.portableSelected.clear();
      S.portablePreview = null;
      renderPortablePreview();
      renderPortableSessions(true);
      renderPortableNotes();
    });
    $("portable-scope").addEventListener("change", (event) => {
      S.portableScope = event.target.value;
      S.portablePreview = null;
      renderPortablePreview();
      renderPortableNotes();
    });
    $("portable-context-mode").addEventListener("change", (event) => {
      S.portableContextMode = event.target.value;
    });
    $("portable-max-tokens").addEventListener("input", (event) => {
      S.portableMaxTokens = event.target.value.trim();
    });
    $("portable-sessions").addEventListener("change", (event) => {
      const cb = event.target.closest("input[data-portable-session]");
      if (!cb) return;
      if (cb.checked) S.portableSelected.add(cb.dataset.portableSession);
      else S.portableSelected.delete(cb.dataset.portableSession);
      $("portable-session-summary").textContent = "来源 " + switchToolLabel(S.portableSource) +
        " 共 " + portableSessionMap().length + " 个会话，已选 " + S.portableSelected.size + " 个";
      updatePortableButtons();
    });
    $("btn-portable-preview").addEventListener("click", previewPortableAction);
    $("btn-portable-create").addEventListener("click", createPortableAction);
    $("btn-portable-pick").addEventListener("click", (event) => {
      event.preventDefault();
      $("portable-file-input").click();
    });
    $("portable-file-input").addEventListener("change", (event) => {
      const file = event.target.files && event.target.files[0];
      event.target.value = "";
      if (file) uploadPortableFile(file);
    });
    const dropZone = $("portable-drop-zone");
    ["dragenter", "dragover"].forEach((name) => {
      dropZone.addEventListener(name, (event) => {
        event.preventDefault();
        event.stopPropagation();
        dropZone.classList.add("dragging");
      });
    });
    ["dragleave", "dragend"].forEach((name) => {
      dropZone.addEventListener(name, (event) => {
        event.preventDefault();
        dropZone.classList.remove("dragging");
      });
    });
    dropZone.addEventListener("drop", (event) => {
      event.preventDefault();
      event.stopPropagation();
      dropZone.classList.remove("dragging");
      const files = event.dataTransfer && event.dataTransfer.files;
      const file = files && files[0];
      if (!file) {
        toast("未检测到拖入的文件", true);
        return;
      }
      uploadPortableFile(file);
    });
    $("btn-portable-inspect-path").addEventListener("click", inspectPortablePathAction);
    $("portable-import-path").addEventListener("keydown", (event) => {
      if (event.key === "Enter") {
        event.preventDefault();
        inspectPortablePathAction();
      }
    });
    $("btn-portable-restore").addEventListener("click", restorePortableAction);
    $("btn-portable-assoc-refresh").addEventListener("click", () => portableAssocAction("status"));
    $("btn-portable-assoc-register").addEventListener("click", () => portableAssocAction("register"));
    $("btn-portable-assoc-unregister").addEventListener("click", () => portableAssocAction("unregister"));

    $("btn-pick-export-path").addEventListener("click", pickExportPath);
    $("btn-export-confirm").addEventListener("click", confirmExport);
    $("btn-export-cancel").addEventListener("click", closeExportModal);
    $("btn-export-close").addEventListener("click", closeExportModal);
    $("export-modal").addEventListener("click", (event) => {
      if (event.target === $("export-modal")) closeExportModal();
    });

    $("btn-pick-import").addEventListener("click", pickImportFile);
    $("btn-start-import").addEventListener("click", startImport);
    if ($("btn-refresh-legacy")) $("btn-refresh-legacy").addEventListener("click", refreshLegacyFrame);
    if ($("btn-refresh-history")) $("btn-refresh-history").addEventListener("click", loadHistory);

    $("btn-settings-refresh").addEventListener("click", async () => {
      await loadOverview();
      await loadReliability(true);
      renderSettings();
      toast("已刷新工具连接与本地记录状态");
    });
    $("btn-save-settings").addEventListener("click", saveCaptureSettings);
    $("btn-global-pause").addEventListener("click", toggleGlobalPause);
    $("btn-reliability-refresh").addEventListener("click", async () => {
      await loadReliability(true);
      toast("已刷新可靠性与本地记录状态");
    });
    $("btn-reliability-integrity").addEventListener("click", async () => {
      try {
        const data = await api("unified/db-integrity", {});
        S.reliabilityResult = { kind: "integrity", data };
        renderReliabilityResult();
        toast(data.ok ? "本地记录完整性检查通过" : "本地记录完整性检查发现问题");
      } catch (err) {
        S.reliabilityResult = { kind: "error", data: { code: err.code, message: err.message } };
        renderReliabilityResult();
        toast("本地记录完整性检查失败：" + (err.message || "未知错误"), true);
      }
    });
    $("btn-reliability-db-backup").addEventListener("click", () =>
      runReliabilityAction("db_backup", "unified/db-backup", {}, "本地记录备份完成"));
    $("btn-reliability-config-backup").addEventListener("click", () =>
      runReliabilityAction("config_backup", "unified/config-backup", { label: "手动配置备份" }, "配置备份完成"));
    $("btn-reliability-recover").addEventListener("click", () =>
      runReliabilityAction("recover", "unified/reliability-recover", {}, "中断操作恢复检查完成"));
    $("btn-reliability-redaction").addEventListener("click", async () => {
      const text = ($("reliability-redaction-input").value || "").trim();
      if (!text) {
        toast("请先输入要检查的文本", true);
        $("reliability-redaction-input").focus();
        return;
      }
      try {
        const data = await api("unified/redaction-preview", { text, path: "manual-preview" });
        S.reliabilityResult = { kind: "redaction", data };
        renderReliabilityResult();
        toast("隐藏敏感信息预览已生成（本地原始内容未改动）");
      } catch (err) {
        S.reliabilityResult = { kind: "error", data: { code: err.code, message: err.message } };
        renderReliabilityResult();
        toast("隐藏敏感信息规则测试失败：" + (err.message || "未知错误"), true);
      }
    });

    $("btn-memory-extract").addEventListener("click", extractMemory);
    $("btn-memory-refresh").addEventListener("click", async () => {
      await loadMemory();
      toast("已刷新开发记忆");
    });
    $("btn-memory-clear-filter").addEventListener("click", () => {
      S.memoryFilters = { status: "", kind: "", query: "" };
      $("memory-search").value = "";
      $("memory-status-filter").value = "";
      $("memory-kind-filter").value = "";
      renderMemoryRequirements();
    });
    $("memory-search").addEventListener("input", (event) => {
      S.memoryFilters.query = event.target.value.trim().toLowerCase();
      renderMemoryRequirements();
    });
    $("btn-context-preview").addEventListener("click", () => previewMemoryContext(false));
    $("btn-context-copy").addEventListener("click", () => {
      if (!S.memoryContext) {
        toast("请先生成上下文预览", true);
        return;
      }
      copyText(S.memoryContext.text, "上下文预览");
    });
    $("btn-memory-edit-close").addEventListener("click", closeMemoryEdit);
    $("btn-memory-edit-cancel").addEventListener("click", closeMemoryEdit);
    $("btn-memory-edit-save").addEventListener("click", saveMemoryEdit);
    $("memory-edit-modal").addEventListener("click", (event) => {
      if (event.target === $("memory-edit-modal")) closeMemoryEdit();
    });

    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape") {
        if (!$("memory-edit-modal").hidden) closeMemoryEdit();
        else if (!$("export-modal").hidden) closeExportModal();
        else if (!$("task-drawer").hidden) closeTaskDrawer();
      }
    });
  }

  function autoScanIfNeeded() {
    if (!S.overview) return;
    if (!S.overview.initialized) return;
    if (Number(S.overview.counts.sessions || 0) > 0) return;
    if ((S.jobs || []).some(isActiveJob)) return;
    try {
      if (window.sessionStorage.getItem("agenttransfer.autoScan")) return;
      window.sessionStorage.setItem("agenttransfer.autoScan", "1");
    } catch (_) { /* ignore */ }
    startScan({});
  }

  async function init() {
    bindEvents();
    await loadHealth();
    await loadOverview();
    let startPage = "home";
    const startOptions = {};
    try {
      const params = new URLSearchParams(window.location.search || "");
      const hash = decodeURIComponent(window.location.hash || "").replace(/^#/, "").replace(/^page-/, "");
      const wanted = params.get("page") || hash;
      if (wanted && wanted !== "memory" && wanted !== "settings" && PAGE_META[wanted]) startPage = wanted;
      const view = String(params.get("view") || "").toLowerCase();
      if (view === "restore" || view === "receive") startOptions.view = "receive";
      if (view === "import") startOptions.importPath = params.get("import_path") || "";
      if (params.get("import_path") && !startOptions.importPath) startOptions.importPath = params.get("import_path");
      if (params.get("source")) startOptions.source = params.get("source");
      if (params.get("project_id")) startOptions.project_id = params.get("project_id");
      if (params.get("query") || params.get("q")) startOptions.query = params.get("query") || params.get("q");
      if (params.get("session_id")) startOptions.sessionId = params.get("session_id");
      if (startPage === "projects" && (params.get("project_id") || params.get("projectId"))) {
        startOptions.projectId = params.get("project_id") || params.get("projectId");
      }
    } catch (_) { /* ignore */ }
    if (startPage === "home") {
      showPage("home");
      renderHome();
    } else {
      await navigate(startPage, startOptions);
    }
    loadGuide(false);
    await refreshJobsNow();
    autoScanIfNeeded();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
