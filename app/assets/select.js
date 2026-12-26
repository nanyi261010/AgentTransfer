/* Session selection page. Renders window.AT_DATA; no data is written back. */
(function () {
  "use strict";

  const D = window.AT_DATA;
  const sources = D.source_and_scope.sources;
  const autoSource = sources.find((s) => s.access.method === "auto_read");
  const manualSource = sources.find((s) => s.access.method !== "auto_read");
  const project = D.source_and_scope.project;
  const DEV_SESSION = "6b0ab3731c92e3dff0b27bbe";

  const mainColumn = document.getElementById("main-column");
  const summaryPanel = document.getElementById("summary-panel");
  const stepHint = document.getElementById("step-hint");
  const appbarSession = document.getElementById("appbar-session");
  const previewModal = document.getElementById("preview-modal");
  const importModal = document.getElementById("import-modal");
  const toastEl = document.getElementById("toast");

  const state = {
    selected: new Map(),
    previewed: new Set(),
    cutoffs: new Map(),
    excluded: new Set(),
    previewKey: null,
    importCounter: 0,
  };

  const keyOf = (source, session) => source.source_id + "::" + session.session_id;

  function initState() {
    for (const source of sources) {
      for (const session of source.sessions) {
        const key = keyOf(source, session);
        state.selected.set(key, !!session.selection.selected);
        state.previewed.add(key);
        if (!session.selection.previewed) state.previewed.delete(key);
        const cutoff = session.selection.cutoff || {};
        state.cutoffs.set(key, cutoff.kind === "message" ? cutoff.message_id : "end");
        if (!session.selection.selected && /剔除/.test(session.selection.reason || "")) {
          state.excluded.add(key);
        }
      }
    }
  }

  function esc(value) {
    return String(value == null ? "" : value).replace(/[&<>"']/g, (ch) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[ch]));
  }

  function fmt(iso) {
    if (!iso) return "—";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return iso;
    return d.toLocaleString("zh-CN", {
      month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit",
    });
  }

  function shortId(id) {
    return id && id.length > 18 ? id.slice(0, 8) + "…" + id.slice(-6) : id;
  }

  function sourceByKey(key) {
    const [sourceId, sessionId] = key.split("::");
    const source = sources.find((s) => s.source_id === sourceId);
    return { source, session: source && source.sessions.find((x) => x.session_id === sessionId) };
  }

  function duplicateCounts() {
    const counts = {};
    for (const session of autoSource.sessions) {
      const title = session.title.value;
      if (title) counts[title] = (counts[title] || 0) + 1;
    }
    return counts;
  }

  const dupCounts = duplicateCounts();

  function selectedItems() {
    const items = [];
    for (const source of sources) {
      for (const session of source.sessions) {
        const key = keyOf(source, session);
        if (state.selected.get(key) && !state.excluded.has(key)) {
          items.push({ source, session, key });
        }
      }
    }
    return items;
  }

  function projectBanner() {
    return `
      <section class="project-banner">
        <div>
          <div class="project-title">
            <strong>${esc(project.display_name)}</strong>
            <span class="badge ok">项目身份已核实</span>
            <span class="badge neutral mono">${esc(project.project_key)}</span>
          </div>
          <div class="project-path">${esc(project.source_path_hint)}</div>
          <div class="project-facts">
            <span>基线 <b class="mono">${esc(D.git_scene.baseline_commit.short_sha)}</b></span>
            <span>分支 <b class="mono">${esc(D.git_scene.repository.branch)}</b></span>
            <span>当前任务 <b>${esc(D.current_task.title)}</b></span>
          </div>
        </div>
        <div class="capability-strip">
          <span class="badge ok">Codex 自动读取可用</span>
          <span class="badge warn">TRAE 自动读取不可用</span>
          <span class="badge info">手动摘录需选截止位置</span>
        </div>
      </section>`;
  }

  function autoCard(session) {
    const key = keyOf(autoSource, session);
    const selected = state.selected.get(key);
    const previewed = state.previewed.has(key);
    const title = session.title.value;
    const dup = title && dupCounts[title] > 1;
    const unknown = session.project_link.status !== "verified";
    const first = session.preview.first_user_message;
    const last = session.preview.last_user_message;
    const titleLine = title
      ? `<span class="session-title">${esc(title)}</span>`
      : `<span class="session-title muted">（无标题会话）</span>`;
    return `
      <article class="session ${selected ? "is-selected" : ""} ${unknown ? "is-unknown" : ""}" data-key="${esc(key)}">
        <input type="checkbox" data-key="${esc(key)}" ${selected ? "checked" : ""} ${previewed ? "" : "disabled"}
               aria-label="选择会话 ${esc(title || session.session_id)}">
        <div class="session-main">
          <div class="session-title-row">
            ${titleLine}
            ${dup ? `<span class="badge violet">同名 ${dupCounts[title]} 条</span>` : ""}
            ${session.title.previous_value ? `<span class="badge info">标题已变更</span>` : ""}
            ${!title ? `<span class="badge warn">标题缺失</span>` : ""}
            ${selected ? `<span class="badge ok">已纳入</span>` : ""}
          </div>
          <div class="session-meta">
            <span>最近活动 ${fmt(session.activity.last_at)}</span>
            <span>${session.activity.message_count} 条消息 · ${session.activity.user_message_count} 条用户</span>
            <span class="mono session-id">${esc(session.session_id)}</span>
          </div>
          ${!title ? `<div class="preview-line empty" style="margin-top:8px">无标题：来源 ${esc(autoSource.product)} · ${fmt(session.activity.last_at)} · 以下为首条与最近一条可识别用户消息</div>` : ""}
          <div class="preview-lines">
            <div class="preview-line"><b>首条</b>${esc(first || "（未识别到用户消息）")}</div>
            <div class="preview-line"><b>最近</b>${esc(last || "（未识别到用户消息）")}</div>
          </div>
          ${session.title.previous_value ? `<div class="session-meta"><span>原标题：${esc(session.title.previous_value)}</span></div>` : ""}
          ${unknown ? `<div class="session-meta"><span>归属未确认：${esc(session.project_link.detail)}</span></div>` : ""}
        </div>
        <div class="session-side">
          <div class="session-actions">
            <button class="btn btn-small" type="button" data-action="preview" data-key="${esc(key)}">${previewed ? "再预览" : "预览"}</button>
          </div>
          ${previewed ? "" : `<span class="hint">预览后才能勾选</span>`}
        </div>
      </article>`;
  }

  function autoSection() {
    const verified = autoSource.sessions
      .filter((s) => s.project_link.status === "verified")
      .sort((a, b) => new Date(b.activity.last_at) - new Date(a.activity.last_at));
    const unknown = autoSource.sessions
      .filter((s) => s.project_link.status !== "verified")
      .sort((a, b) => new Date(b.activity.last_at) - new Date(a.activity.last_at));
    return `
      <section class="panel source-section" aria-labelledby="auto-title">
        <div class="source-head">
          <div class="source-icon auto">CX</div>
          <div class="source-head-main">
            <div class="source-title" id="auto-title">
              <strong>${esc(autoSource.product)}</strong>
              <span class="badge neutral mono">${esc(autoSource.version)}</span>
              <span class="badge info">国际版</span>
              <span class="badge neutral">桌面端</span>
            </div>
            <div class="source-sub">${esc(autoSource.access.adapter)} · 只读；已实测可列出会话、项目归属、标题与原文</div>
          </div>
          <span class="badge ok">自动读取 · 已验证</span>
        </div>
        <div class="source-body">
          <div class="source-note"><span class="note-mark">i</span><span>按最近活动排序。同名会话显示预览与稳定 ID；归属不明确的材料单独分组，勾选前需确认。</span></div>
          <div class="group-head"><span class="group-title">已核实属于本项目</span><span class="group-count">${verified.length} 条</span></div>
          <div class="session-list">${verified.map(autoCard).join("")}</div>
          ${unknown.length ? `
            <div class="group-head"><span class="group-title">归属未确认</span><span class="group-count">${unknown.length} 条</span></div>
            <div class="session-list">${unknown.map(autoCard).join("")}</div>` : ""}
        </div>
      </section>`;
  }

  function manualMessagesUpTo(session) {
    const cutoff = state.cutoffs.get(keyOf(manualSource, session));
    if (cutoff === "end" || !cutoff) return session.messages;
    const idx = session.messages.findIndex((m) => m.message_id === cutoff);
    return idx < 0 ? session.messages : session.messages.slice(0, idx + 1);
  }

  function manualCard(session) {
    const key = keyOf(manualSource, session);
    const selected = state.selected.get(key);
    const previewed = state.previewed.has(key);
    const excluded = state.excluded.has(key);
    const cutoff = state.cutoffs.get(key);
    const upTo = manualMessagesUpTo(session);
    const afterCount = session.messages.length - upTo.length;
    const cutoffIdx = cutoff === "end" || !cutoff
      ? session.messages.length
      : session.messages.findIndex((m) => m.message_id === cutoff) + 1;
    const options = session.messages.map((m, i) =>
      `<option value="${esc(m.message_id)}" ${cutoff === m.message_id ? "selected" : ""}>第 ${i + 1} 段：${esc(m.text.slice(0, 26))}${m.text.length > 26 ? "…" : ""}</option>`
    ).join("") + `<option value="end" ${cutoff === "end" ? "selected" : ""}>会话末尾（全部 ${session.messages.length} 段）</option>`;
    const excerpt = upTo.slice(0, 3).map((m) => `<span>${esc(m.text)}</span>`).join("");
    const more = upTo.length > 3 ? `<span class="after">… 另有 ${upTo.length - 3} 段已纳入</span>` : "";
    const afterLine = afterCount > 0
      ? `<span class="cut-marker">截止线 · 之后 ${afterCount} 段不纳入</span><span class="after">${esc(session.messages[upTo.length].text)}</span>`
      : `<span class="cut-marker">截止于会话末尾</span>`;
    return `
      <article class="session ${selected ? "is-selected" : ""} ${excluded ? "is-excluded" : ""}" data-key="${esc(key)}">
        <input type="checkbox" data-key="${esc(key)}" ${selected ? "checked" : ""} ${excluded || !previewed ? "disabled" : ""}
               aria-label="选择摘录 ${esc(session.title.value)}">
        <div class="session-main">
          <div class="session-title-row">
            <span class="session-title">${esc(session.title.value)}</span>
            <span class="badge warn">归属未核验</span>
            ${session.uiOnly ? `<span class="badge neutral">仅本次预演</span>` : ""}
            ${excluded ? `<span class="badge bad">已剔除</span>` : ""}
            ${selected && !excluded ? `<span class="badge ok">已纳入</span>` : ""}
          </div>
          <div class="session-meta">
            <span>导入 ${fmt(session.activity.last_at)}</span>
            <span>${session.messages.length} 段摘录 · 角色未识别</span>
            <span class="mono session-id">${esc(session.session_id)}</span>
          </div>
          <div class="cutoff-box">
            <div class="cutoff-row">
              <label for="cutoff-${esc(key)}">截止位置</label>
              <select id="cutoff-${esc(key)}" data-action="cutoff" data-key="${esc(key)}" ${excluded ? "disabled" : ""}>
                ${options}
              </select>
            </div>
            <div class="cutoff-note">当前纳入 <b>${cutoffIdx}</b> / ${session.messages.length} 段；截止后内容不会进入交接。</div>
          </div>
          <div class="manual-excerpt">${excerpt}${more}${afterLine}</div>
        </div>
        <div class="session-side">
          <div class="session-actions">
            <button class="btn btn-small" type="button" data-action="preview" data-key="${esc(key)}">${previewed ? "再预览" : "预览"}</button>
            ${excluded
              ? `<button class="btn btn-small" type="button" data-action="restore" data-key="${esc(key)}">恢复</button>`
              : `<button class="btn btn-small btn-danger-ghost" type="button" data-action="exclude" data-key="${esc(key)}">剔除</button>`}
          </div>
          ${previewed ? "" : `<span class="hint">预览后才能勾选</span>`}
        </div>
      </article>`;
  }

  function manualSection() {
    return `
      <section class="panel source-section" aria-labelledby="manual-title">
        <div class="source-head">
          <div class="source-icon manual">TR</div>
          <div class="source-head-main">
            <div class="source-title" id="manual-title">
              <strong>${esc(manualSource.product)}</strong>
              <span class="badge neutral mono">${esc(manualSource.version)}</span>
              <span class="badge warn">国内版</span>
              <span class="badge neutral">IDE 对话</span>
            </div>
            <div class="source-sub">本机实测：消息库不是可读 SQLite，无法读取原文；以下为手工导入/摘录</div>
          </div>
          <span class="badge bad">自动读取不可用</span>
        </div>
        <div class="source-body">
          <div class="source-note warn"><span class="note-mark">!</span><span><strong>归属未核验：</strong>摘录的角色、原消息时间与项目归属都不能由本机证明。请逐条预览、选定截止位置；无关摘录应剔除。</span></div>
          <div class="group-head">
            <span class="group-title">手工导入条目</span>
            <span class="group-count">${manualSource.sessions.length} 条</span>
          </div>
          <div class="session-list">${manualSource.sessions.map(manualCard).join("")}</div>
          <div style="margin-top:12px">
            <button class="btn" type="button" data-action="import-open">＋ 新增一段手工摘录</button>
          </div>
        </div>
      </section>`;
  }

  function summary() {
    const items = selectedItems();
    const autoCount = items.filter((i) => i.source.access.method === "auto_read").length;
    const manualCount = items.length - autoCount;
    const unknownSelected = items.filter((i) =>
      i.source.access.method === "auto_read" && i.session.project_link.status !== "verified"
    );
    const manualSelected = items.filter((i) => i.source.access.method !== "auto_read");
    const rows = items.map(({ source, session, key }) => {
      const manual = source.access.method !== "auto_read";
      return `
        <div class="summary-item ${manual ? "manual" : ""}">
          <span class="dot"></span>
          <span>${esc(session.title.value || "（无标题会话）")}
            <span class="meta">${esc(source.tool)} · ${manual ? "归属未核验" : "已核实"} · ${fmt(session.activity.last_at)}</span>
          </span>
        </div>`;
    }).join("");
    return `
      <h3>本次交接</h3>
      <div class="summary-big"><b>${items.length}</b><span>条材料已纳入</span></div>
      <div class="summary-list">
        ${items.length ? rows : `<div class="summary-empty">尚未勾选。先在左侧预览，再勾选或纳入。</div>`}
      </div>
      ${manualCount ? `<div class="summary-warning">${manualCount} 段摘录归属未核验，接手页会显示提示。</div>` : ""}
      ${unknownSelected.length ? `<div class="summary-warning">${unknownSelected.length} 条材料项目归属未确认，需发送者确认。</div>` : ""}
      <div class="summary-divider"></div>
      <div class="capability-row" style="display:grid;gap:7px">
        <div class="cap-row"><span>Codex 自动读取</span><b style="color:var(--accent)">已验证 · ${autoCount} 条</b></div>
        <div class="cap-row"><span>TRAE 手动摘录</span><b style="color:var(--amber)">归属未核验 · ${manualCount} 条</b></div>
      </div>
      <div class="summary-divider"></div>
      <button class="btn btn-primary btn-block" type="button" data-action="go-handoff" ${items.length ? "" : "disabled"}>
        预览接手卡 →
      </button>
      <div style="margin-top:8px;text-align:center;color:var(--muted);font-size:10.8px">
        打开预置样例接手卡；本页选择不写回 JSON
      </div>`;
  }

  function render() {
    mainColumn.innerHTML = projectBanner() + autoSection() + manualSection() + `
      <div class="footnote">
        自动读取只读取本机可见材料，不写入来源目录。样例中的预约会话为验收构造；真实开发会话
        <span class="mono">${esc(DEV_SESSION)}</span> 保留在 TRAE 中，未导出。
      </div>`;
    summaryPanel.innerHTML = summary();
    const items = selectedItems();
    const auto = items.filter((i) => i.source.access.method === "auto_read").length;
    const manual = items.length - auto;
    stepHint.textContent = `${auto} 条自动会话 + ${manual} 段手动摘录已纳入`;
    appbarSession.textContent = "开发会话 " + DEV_SESSION.slice(0, 8) + "… 已保留";
  }

  function showToast(message, warn) {
    toastEl.textContent = message;
    toastEl.className = "toast show" + (warn ? " warn" : "");
    clearTimeout(showToast.timer);
    showToast.timer = setTimeout(() => {
      toastEl.className = "toast";
    }, 2600);
  }

  function selectedCutoff(session) {
    const cutoff = state.cutoffs.get(keyOf(manualSource, session));
    if (!cutoff || cutoff === "end") return { kind: "end", index: session.messages.length };
    const index = session.messages.findIndex((m) => m.message_id === cutoff);
    return { kind: "message", index: index < 0 ? session.messages.length : index + 1, messageId: cutoff };
  }

  function renderPreviewModal(source, session) {
    const isManual = source.access.method !== "auto_read";
    const key = keyOf(source, session);
    const selected = state.selected.get(key);
    const cutoff = isManual ? selectedCutoff(session) : { kind: "end", index: session.messages.length };
    document.getElementById("preview-title").textContent = session.title.value || "（无标题会话）";
    document.getElementById("preview-sub").innerHTML = `
      <span>${esc(source.product)} · ${esc(source.version)}</span>
      <span class="mono">${esc(session.session_id)}</span>
      <span>${esc(source.access.method === "auto_read" ? "自动读取" : "手动摘录")}</span>
      ${isManual ? `<span class="badge warn no-dot">归属未核验</span>` : `<span class="badge ok no-dot">项目归属已核实</span>`}`;
    const rows = session.messages.map((m, i) => {
      const after = isManual && i >= cutoff.index;
      const roleLabel = m.role === "unknown" ? "摘录" : m.role;
      return `
        <div class="msg ${after ? "is-after-cutoff" : ""}">
          <span class="msg-role ${esc(m.role)}">${esc(roleLabel)}</span>
          <div class="msg-body">
            <div class="msg-meta">
              <span>${fmt(m.created_at)}${isManual ? "（导入时间）" : ""}</span>
              <span class="mono">${esc(m.message_id)}</span>
              ${isManual ? `<span>角色/归属未核验</span>` : ""}
            </div>
            <div class="msg-text">${esc(m.text)}</div>
          </div>
        </div>
        ${isManual && cutoff.kind === "message" && i + 1 === cutoff.index ? `<div class="cut-divider">截止位置 · 以下 ${session.messages.length - cutoff.index} 段不纳入</div>` : ""}`;
    }).join("");
    document.getElementById("preview-body").innerHTML = rows;
    const hint = document.getElementById("preview-hint");
    hint.textContent = isManual
      ? "已预览。勾选在左侧，或直接纳入；截止位置可在列表中调整。"
      : "已预览。勾选左侧复选框，或直接纳入。";
    const accept = document.getElementById("preview-accept");
    accept.textContent = state.excluded.has(key) ? "恢复并纳入" : (selected ? "已纳入 · 关闭" : "纳入交接");
    accept.dataset.key = key;
  }

  function openPreview(key) {
    const { source, session } = sourceByKey(key);
    if (!source || !session) return;
    state.previewed.add(key);
    state.previewKey = key;
    render();
    renderPreviewModal(source, session);
    previewModal.hidden = false;
  }

  function closePreview() {
    previewModal.hidden = true;
  }

  function acceptPreview() {
    const key = document.getElementById("preview-accept").dataset.key || state.previewKey;
    if (!key) return;
    state.excluded.delete(key);
    state.selected.set(key, true);
    state.previewed.add(key);
    closePreview();
    render();
    showToast("已纳入本次交接。");
  }

  function toggleExclude(key, exclude) {
    if (exclude) {
      state.excluded.add(key);
      state.selected.set(key, false);
      showToast("已剔除无关摘录；可点「恢复」撤回。", true);
    } else {
      state.excluded.delete(key);
      showToast("已恢复该摘录。");
    }
    render();
  }

  function openImport() {
    document.getElementById("import-name").value = "";
    document.getElementById("import-text").value = "";
    updateImportCutoff();
    importModal.hidden = false;
    document.getElementById("import-name").focus();
  }

  function updateImportCutoff() {
    const lines = document.getElementById("import-text").value.split(/\r?\n/).map((x) => x.trim()).filter(Boolean);
    const select = document.getElementById("import-cutoff");
    const previous = select.value;
    select.innerHTML = `<option value="end">会话末尾（全部 ${lines.length} 段）</option>` +
      lines.map((line, i) => `<option value="${i}">第 ${i + 1} 段：${esc(line.slice(0, 28))}${line.length > 28 ? "…" : ""}</option>`).join("");
    if ([...select.options].some((o) => o.value === previous)) select.value = previous;
  }

  function addImport() {
    const name = document.getElementById("import-name").value.trim() || "未命名摘录";
    const lines = document.getElementById("import-text").value.split(/\r?\n/).map((x) => x.trim()).filter(Boolean);
    if (!lines.length) {
      showToast("请先粘贴至少一段摘录。", true);
      return;
    }
    const cutoffValue = document.getElementById("import-cutoff").value;
    const cutoffIndex = cutoffValue === "end" ? lines.length - 1 : Number(cutoffValue);
    const now = new Date().toISOString();
    const id = "ui-import-" + (++state.importCounter);
    const messages = lines.map((text, i) => ({
      message_id: "u" + (i + 1),
      ordinal: i + 1,
      role: "unknown",
      created_at: now,
      text,
      native_ref: { kind: "manual", value: "页面新增第 " + (i + 1) + " 段" },
      ownership: "unverified",
    }));
    const session = {
      session_id: id,
      id_kind: "derived",
      title: { value: name, origin: "user", previous_value: null, is_duplicate: false },
      activity: { started_at: now, last_at: now, message_count: messages.length, user_message_count: 0 },
      project_link: { status: "unverified", method: "user_declared", matched_path: "", detail: "页面内新增摘录；未核验归属。" },
      preview: {
        role_verified: false, first_user_message: null, last_user_message: null,
        first_excerpt: lines[0], last_excerpt: lines[lines.length - 1],
      },
      selection: {
        selected: true, previewed: true,
        cutoff: { kind: "message", message_id: messages[cutoffIndex].message_id, label: "第 " + (cutoffIndex + 1) + " 段", inclusive: true },
        reason: "页面内新增；仅本次预演，不写回样例 JSON。",
      },
      completeness: { truncated: true, missing: ["原消息时间", "角色", "会话真实标题", "项目归属证明"] },
      content_fingerprint: "sha256:" + "0".repeat(64),
      messages,
      uiOnly: true,
    };
    manualSource.sessions.push(session);
    const key = keyOf(manualSource, session);
    state.selected.set(key, true);
    state.previewed.add(key);
    state.cutoffs.set(key, messages[cutoffIndex].message_id);
    importModal.hidden = true;
    render();
    showToast("已加入 1 段摘录（归属未核验）。");
  }

  document.addEventListener("click", (event) => {
    const target = event.target.closest("[data-action]");
    if (!target) return;
    const action = target.dataset.action;
    const key = target.dataset.key;
    if (action === "preview") openPreview(key);
    if (action === "exclude") toggleExclude(key, true);
    if (action === "restore") toggleExclude(key, false);
    if (action === "import-open") openImport();
    if (action === "go-handoff") {
      if (!selectedItems().length) {
        showToast("至少预览并勾选一条材料。", true);
        return;
      }
      window.location.href = "handoff.html";
    }
  });

  document.addEventListener("change", (event) => {
    const el = event.target;
    if (el.matches('input[type="checkbox"][data-key]')) {
      const key = el.dataset.key;
      if (el.checked && !state.previewed.has(key)) {
        el.checked = false;
        showToast("请先预览该会话，再勾选。", true);
        return;
      }
      state.selected.set(key, el.checked);
      render();
      return;
    }
    if (el.matches('select[data-action="cutoff"]')) {
      state.cutoffs.set(el.dataset.key, el.value);
      render();
    }
  });

  document.getElementById("preview-close").addEventListener("click", closePreview);
  document.getElementById("preview-cancel").addEventListener("click", closePreview);
  document.getElementById("preview-accept").addEventListener("click", acceptPreview);
  previewModal.addEventListener("click", (e) => {
    if (e.target === previewModal) closePreview();
  });

  document.getElementById("import-close").addEventListener("click", () => { importModal.hidden = true; });
  document.getElementById("import-cancel").addEventListener("click", () => { importModal.hidden = true; });
  document.getElementById("import-add").addEventListener("click", addImport);
  document.getElementById("import-text").addEventListener("input", updateImportCutoff);
  importModal.addEventListener("click", (e) => {
    if (e.target === importModal) importModal.hidden = true;
  });

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      closePreview();
      importModal.hidden = true;
    }
  });

  initState();
  render();
})();
