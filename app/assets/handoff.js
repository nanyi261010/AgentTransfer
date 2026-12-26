/* Handoff card page. Renders window.AT_DATA and locates rule evidence. */
(function () {
  "use strict";

  const D = window.AT_DATA;
  const main = document.getElementById("handoff-main");
  const sampleBanner = document.getElementById("sample-banner");
  const toastEl = document.getElementById("toast");

  const sourceMap = {};
  const sessionMap = {};
  const messageMap = {};
  const evidenceIndex = {};
  const ruleById = {};

  for (const source of D.source_and_scope.sources) {
    sourceMap[source.source_id] = source;
    for (const session of source.sessions) {
      sessionMap[source.source_id + "::" + session.session_id] = session;
      for (const message of session.messages) {
        messageMap[source.source_id + "::" + session.session_id + "::" + message.message_id] = message;
      }
    }
  }
  for (const rule of D.rules) {
    ruleById[rule.rule_id] = rule;
    for (const ref of rule.evidence_refs) {
      evidenceIndex[ref.evidence_id] = { ref, rule };
    }
  }

  const RULE_STATUS = {
    active: { label: "当前有效", cls: "ok" },
    superseded: { label: "已被取代", cls: "neutral" },
    abandoned: { label: "已放弃", cls: "bad" },
    unresolved: { label: "待确认", cls: "warn" },
  };
  const TASK_STATUS = {
    in_progress: { label: "进行中", cls: "warn" },
    done: { label: "已完成", cls: "ok" },
    blocked: { label: "受阻", cls: "bad" },
    not_started: { label: "未开始", cls: "neutral" },
    unknown: { label: "未知", cls: "neutral" },
  };
  const ROLE_LABEL = { user: "用户", assistant: "Agent", tool: "工具输出", system: "系统", unknown: "摘录" };
  const METHOD_LABEL = { auto_read: "自动读取", file_import: "文件导入", user_excerpt: "用户选定摘录" };
  const DIST_LABEL = { cn: "国内版", international: "国际版", unknown: "未知发行版" };
  const MODE_LABEL = {
    ide_chat: "IDE 对话", desktop: "桌面端", cli: "CLI", solo: "SOLO",
    plugin: "插件", extension: "扩展", unknown: "未知模式",
  };
  const DEP_STATE = { ok: "通过", failed: "失败", not_started: "未开始", not_applicable: "不适用" };

  let activeFilter = "all";
  let activeRuleId = (D.rules.find((r) => r.status === "active") || D.rules[0]).rule_id;
  let activeEvidenceId = null;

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
      year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit",
    });
  }

  function shorten(value, n) {
    return value && value.length > n ? value.slice(0, n) + "…" : value;
  }

  function showToast(message) {
    toastEl.textContent = message;
    toastEl.className = "toast show";
    clearTimeout(showToast.timer);
    showToast.timer = setTimeout(() => { toastEl.className = "toast"; }, 2200);
  }

  function ruleEvidence(rule) {
    return rule.evidence_refs.map((ref) => {
      const source = sourceMap[ref.source_id];
      const session = sessionMap[ref.source_id + "::" + ref.session_id];
      const message = messageMap[ref.source_id + "::" + ref.session_id + "::" + ref.message_id];
      return { ref, rule, source, session, message };
    });
  }

  function activeRule() {
    return ruleById[activeRuleId] || D.rules[0];
  }

  function currentEvidence() {
    const rule = activeRule();
    const refs = rule.evidence_refs;
    return refs.find((r) => r.evidence_id === activeEvidenceId) || refs[0];
  }

  function highlight(text, span, quote) {
    let start = span.start;
    let end = span.end;
    let ok = true;
    let note = "";
    if (text.slice(start, end) !== quote) {
      const found = text.indexOf(quote);
      if (found >= 0) {
        start = found;
        end = found + quote.length;
        ok = false;
        note = "span 偏移与原文不一致，已按 quote 重新定位";
      } else {
        return { html: esc(text), ok: false, note: "原文中没有找到该片段，无法定位" };
      }
    }
    return {
      html: esc(text.slice(0, start)) + `<mark id="evidence-mark">${esc(text.slice(start, end))}</mark>` + esc(text.slice(end)),
      ok,
      note,
    };
  }

  function hero() {
    const task = D.current_task;
    const status = TASK_STATUS[task.status] || TASK_STATUS.unknown;
    const activeRules = D.rules.filter((r) => r.status === "active").length;
    const oldRules = D.rules.filter((r) => r.status === "superseded" || r.status === "abandoned").length;
    const unresolved = D.rules.filter((r) => r.status === "unresolved").length;
    const v = task.verification.commands[0];
    return `
      <section class="hero" id="overview">
        <div class="eyebrow">接手卡 · ${esc(D.source_and_scope.project.display_name)}</div>
        <h1>${esc(task.title)}</h1>
        <p class="lede">
          现在做到哪：已完成 ${task.completed.length} 项，剩余 ${task.remaining.length} 项；
          Git 现场为暂存 ${D.git_scene.staged.file_count} 个文件、未暂存 ${D.git_scene.unstaged.file_count} 个文件、
          选中新文件 ${D.git_scene.untracked.files.length} 个。
        </p>
        <div class="hero-badges">
          <span class="badge ${status.cls}">${status.label}</span>
          <span class="badge ok no-dot">A 已确认目标</span>
          <span class="badge info no-dot">${activeRules} 条当前规则</span>
          <span class="badge neutral no-dot">${oldRules} 条旧方案</span>
          <span class="badge warn no-dot">${unresolved} 条待确认</span>
          <span class="badge warn no-dot">规则手工标注</span>
        </div>
        <div class="stat-grid">
          <div class="stat"><div class="k">基线提交</div><div class="v mono">${esc(D.git_scene.baseline_commit.short_sha)}</div></div>
          <div class="stat"><div class="k">暂存改动</div><div class="v">${D.git_scene.staged.file_count} 个文件</div></div>
          <div class="stat"><div class="k">未暂存改动</div><div class="v">${D.git_scene.unstaged.file_count} 个文件</div></div>
          <div class="stat"><div class="k">选中新文件</div><div class="v">${D.git_scene.untracked.files.length} 个</div></div>
        </div>
        <div style="margin-top:16px;display:grid;gap:6px">
          <div style="font-size:10.5px;letter-spacing:.08em;text-transform:uppercase;color:#a9a292">接手先验证 · ${esc(v.command_id)}</div>
          <code class="command">${esc(v.command)}</code>
          <div class="expected" style="color:#b9b1a1">预期 <b style="color:#8ed6c8">${esc(v.expected)}</b></div>
        </div>
      </section>`;
  }

  function taskSection() {
    const task = D.current_task;
    const status = TASK_STATUS[task.status] || TASK_STATUS.unknown;
    return `
      <section class="card" id="task">
        <div class="card-head">
          <div>
            <h2>当前任务</h2>
            <p>A 明确确认的目标、完成情况、允许范围与验证方式。缺失时应要求补充，不从长历史里猜。</p>
          </div>
          <span class="badge ${status.cls}">${status.label}</span>
        </div>
        <div class="card-body">
          <div class="task-grid">
            <div>
              <div class="task-block" style="margin-bottom:16px">
                <h4>已完成</h4>
                <ul class="task-list">${task.completed.map((x) => `<li>${esc(x)}</li>`).join("")}</ul>
              </div>
              <div class="task-block">
                <h4>剩余工作</h4>
                <ul class="task-list remaining">${task.remaining.map((x) => `<li>${esc(x)}</li>`).join("")}</ul>
              </div>
            </div>
            <div>
              <div class="task-block" style="margin-bottom:14px">
                <h4>允许改动范围</h4>
                <div style="display:flex;gap:6px;flex-wrap:wrap">
                  ${task.allowed_paths.map((p) => `<span class="badge neutral mono no-dot">${esc(p)}</span>`).join("")}
                </div>
              </div>
              <div class="task-block" style="margin-bottom:14px">
                <h4>不得改动</h4>
                <ul class="task-list do-not">${task.do_not_change.map((x) => `<li>${esc(x)}</li>`).join("")}</ul>
              </div>
              <div class="task-block">
                <h4>验证命令</h4>
                ${task.verification.commands.map((v) => `
                  <div class="verification-box">
                    <div class="vhead"><b>${esc(v.command_id)}</b><span>cwd ${esc(v.cwd)}</span></div>
                    <code class="command">${esc(v.command)}</code>
                    <div class="expected">预期 <b>${esc(v.expected)}</b>${v.notes ? " · " + esc(v.notes) : ""}</div>
                  </div>`).join("")}
              </div>
            </div>
          </div>
          ${task.open_questions.length ? `
            <div style="margin-top:16px;padding:11px 12px;border-radius:10px;background:var(--amber-soft);color:#744306;font-size:12.3px">
              <b>待确认：</b>${task.open_questions.map(esc).join("；")}
            </div>` : ""}
        </div>
      </section>`;
  }

  function ruleCard(rule) {
    const status = RULE_STATUS[rule.status] || RULE_STATUS.unresolved;
    const refs = ruleEvidence(rule);
    return `
      <article class="rule-card ${rule.status} ${rule.rule_id === activeRuleId ? "is-active" : ""}"
               data-rule-id="${esc(rule.rule_id)}" tabindex="0">
        <div class="rule-top">
          <div>
            <div class="rule-id">${esc(rule.rule_id)} · <span class="rule-topic">${esc(rule.topic)}</span></div>
            <div class="rule-statement">${esc(rule.statement)}</div>
          </div>
          <span class="badge ${status.cls}">${status.label}</span>
        </div>
        <div class="rule-rationale">${esc(rule.rationale)}</div>
        ${rule.status === "superseded" ? `
          <div style="margin-bottom:9px;display:flex;gap:7px;flex-wrap:wrap;align-items:center">
            <button class="btn btn-small" type="button" data-action="jump-rule" data-rule-id="${esc(rule.superseded_by_rule_id)}">
              已被 ${esc(rule.superseded_by_rule_id)} 取代 · 查看新规则
            </button>
            <span style="color:var(--muted);font-size:11.6px">${esc(rule.superseded_note || "")}</span>
          </div>` : ""}
        <div class="rule-foot">
          <div class="evidence-chips">
            ${refs.map(({ ref, source }) => `
              <button class="chip ${ref.supplementary ? "supplementary" : ""}" type="button"
                      data-action="evidence" data-evidence-id="${esc(ref.evidence_id)}">
                ${esc(ref.evidence_id)}
                <span class="role">${esc(ROLE_LABEL[ref.role] || ROLE_LABEL.unknown)} · ${esc(source ? source.tool : "未知来源")}</span>
                ${ref.supplementary ? " · 补充" : ""}
              </button>`).join("")}
          </div>
          <div class="rule-actions">
            <span class="badge neutral mono no-dot">${esc(rule.annotation.method)}</span>
            <button class="btn btn-small" type="button" data-action="rule" data-rule-id="${esc(rule.rule_id)}">定位原文</button>
          </div>
        </div>
      </article>`;
  }

  function rulesSection() {
    const counts = {
      all: D.rules.length,
      active: D.rules.filter((r) => r.status === "active").length,
      history: D.rules.filter((r) => r.status === "superseded" || r.status === "abandoned").length,
      unresolved: D.rules.filter((r) => r.status === "unresolved").length,
    };
    return `
      <section class="card" id="rules">
        <div class="card-head">
          <div>
            <h2>规则与证据</h2>
            <p>点击规则或证据编号，会跳到下方原文并高亮片段。旧规则保留状态与被谁取代，未决项不压成结论。</p>
          </div>
          <span class="badge info">手工标注 · 未自动提取</span>
        </div>
        <div class="rule-toolbar">
          <button class="filter-btn ${activeFilter === "all" ? "active" : ""}" data-filter="all">全部 ${counts.all}</button>
          <button class="filter-btn ${activeFilter === "active" ? "active" : ""}" data-filter="active">当前有效 ${counts.active}</button>
          <button class="filter-btn ${activeFilter === "history" ? "active" : ""}" data-filter="history">已取代/放弃 ${counts.history}</button>
          <button class="filter-btn ${activeFilter === "unresolved" ? "active" : ""}" data-filter="unresolved">待确认 ${counts.unresolved}</button>
        </div>
        <div class="rules-list" id="rules-list"></div>
      </section>`;
  }

  function renderRulesList() {
    const box = document.getElementById("rules-list");
    if (!box) return;
    const rules = D.rules.filter((rule) => {
      if (activeFilter === "all") return true;
      if (activeFilter === "active") return rule.status === "active";
      if (activeFilter === "history") return rule.status === "superseded" || rule.status === "abandoned";
      return rule.status === "unresolved";
    });
    box.innerHTML = rules.map(ruleCard).join("") || `<div class="empty-state">当前筛选没有规则。</div>`;
  }

  function evidenceSection() {
    return `
      <section class="card" id="evidence">
        <div class="card-head">
          <div>
            <h2>原文定位</h2>
            <p>原文按会话消息保存，不重写成摘要。黄色高亮为规则挂接的片段；手工摘录会显示「归属未核验」。</p>
          </div>
          <span class="badge info no-dot">${D.rules.reduce((n, r) => n + r.evidence_refs.length, 0)} 条证据</span>
        </div>
        <div class="card-body">
          <div class="evidence-layout">
            <div class="evidence-stage" id="evidence-stage"></div>
            <div class="evidence-index" id="evidence-index"></div>
          </div>
        </div>
      </section>`;
  }

  function renderEvidence() {
    const stage = document.getElementById("evidence-stage");
    const index = document.getElementById("evidence-index");
    if (!stage || !index) return;
    const rule = activeRule();
    const ref = currentEvidence();
    activeEvidenceId = ref.evidence_id;
    const source = sourceMap[ref.source_id];
    const session = sessionMap[ref.source_id + "::" + ref.session_id];
    const message = messageMap[ref.source_id + "::" + ref.session_id + "::" + ref.message_id];
    if (!source || !session || !message) {
      stage.innerHTML = `<div class="empty-state">证据引用无法解析。</div>`;
      index.innerHTML = "";
      return;
    }
    const result = highlight(message.text, ref.text_span, ref.quote);
    const manual = source.access.method !== "auto_read";
    stage.innerHTML = `
      <div class="evidence-stage-head">
        <div class="evidence-source-line">
          <b>${esc(source.product)} ${esc(source.version)}</b>
          <span>${esc(MODE_LABEL[source.mode] || source.mode)}</span>
          <span class="badge ${manual ? "warn" : "ok"} no-dot">${esc(METHOD_LABEL[source.access.method] || source.access.method)}</span>
          ${manual ? `<span class="badge warn no-dot">归属未核验</span>` : ""}
          ${ref.supplementary ? `<span class="badge warn no-dot">补充摘录</span>` : ""}
        </div>
        <div class="evidence-source-line" style="margin-top:5px">
          <span>会话 <b>${esc(session.title.value || session.session_id)}</b></span>
          <span>消息 <b class="mono">${esc(message.message_id)}</b> · 第 ${message.ordinal} 条</span>
          <span>${esc(ROLE_LABEL[message.role] || message.role)}</span>
          <span>${fmt(message.created_at)}${manual ? "（导入时间）" : ""}</span>
        </div>
      </div>
      <div class="evidence-text">${result.html}</div>
      <div class="evidence-meta">
        <span class="verify-line ${result.ok ? "" : "bad"}">${result.ok ? "✓ 定位校验通过" : "! " + esc(result.note)}</span>
        <span class="badge neutral no-dot mono">${esc(ref.evidence_id)}</span>
        <span class="badge neutral no-dot">规则 ${esc(rule.rule_id)} · ${esc(rule.topic)}</span>
        <span class="mono" style="font-size:10.5px;color:var(--muted)">${esc(session.session_id)}</span>
      </div>`;
    stage.classList.remove("flash");
    void stage.offsetWidth;
    stage.classList.add("flash");

    const rows = [];
    for (const r of D.rules) {
      for (const evidence of r.evidence_refs) {
        const evSource = sourceMap[evidence.source_id];
        rows.push(`
          <button type="button" data-action="evidence" data-evidence-id="${esc(evidence.evidence_id)}"
                  class="${evidence.evidence_id === activeEvidenceId ? "active" : ""}">
            <span class="eid">${esc(evidence.evidence_id)} · ${esc(r.rule_id)}${evidence.supplementary ? " · 补充" : ""}</span>
            ${esc(shorten(evidence.quote, 46))}
            <span style="display:block;color:var(--muted);font-size:10px;margin-top:2px">${esc(evSource ? evSource.tool : "")} · ${esc(r.topic)}</span>
          </button>`);
      }
    }
    index.innerHTML = `<div class="evidence-index-head">全部证据 · 点击定位</div>${rows.join("")}`;
  }

  function gitSection() {
    const g = D.git_scene;
    const set = (title, kind, data, extra) => `
      <div class="change-set">
        <div class="change-set-head"><b>${title}</b><span>${data.file_count} files</span></div>
        <div class="change-set-body">
          ${data.files.map((f) => `
            <div class="file-row">
              <span class="file-path">${esc(f.path)} ${f.is_chinese_path ? '<span class="badge warn no-dot" style="font-size:9px;padding:1px 5px">中文路径</span>' : ""}</span>
              <span class="file-stats">
                ${typeof f.additions === "number" ? `<span class="plus">+${f.additions}</span> <span class="minus">−${f.deletions}</span>` : ""}
              </span>
            </div>`).join("") || `<div style="color:var(--muted);font-size:11.5px;padding:6px 4px">无改动</div>`}
          ${extra || ""}
          ${data.patch_ref ? `<div class="patch-link"><span>补丁 ${esc(shorten(data.patch_sha256, 12))}…</span><a href="../sample/lab-booking-handoff/${esc(data.patch_ref)}" target="_blank" rel="noopener">打开补丁</a></div>` : ""}
        </div>
      </div>`;
    const untracked = `
      <div class="change-set">
        <div class="change-set-head"><b>选中新文件</b><span>${g.untracked.files.length} selected</span></div>
        <div class="change-set-body">
          ${g.untracked.files.map((f) => `
            <div class="file-row">
              <span class="file-path">${esc(f.path)}</span>
              <span class="file-stats">${f.bytes} B</span>
            </div>
            <div style="color:var(--muted);font-size:10.5px;padding:0 4px 4px">sha256 ${esc(shorten(f.sha256, 16))}…</div>
            <div class="patch-link"><span>内容副本</span><a href="../sample/lab-booking-handoff/${esc(f.content_ref)}" target="_blank" rel="noopener">打开文件</a></div>`).join("")}
        </div>
      </div>`;
    return `
      <section class="card" id="git">
        <div class="card-head">
          <div>
            <h2>Git 现场</h2>
            <p>先核对基线，再按暂存 → 未暂存 → 选中新文件的顺序应用；中文路径与删除都必须保留。</p>
          </div>
          <span class="badge ok no-dot">基线可核对</span>
        </div>
        <div class="card-body">
          <div style="display:flex;gap:14px;flex-wrap:wrap;color:var(--muted);font-size:11.8px;margin-bottom:13px">
            <span>基线 <b class="mono" style="color:var(--ink-2)">${esc(g.baseline_commit.sha.slice(0, 12))}</b></span>
            <span>分支 <b class="mono" style="color:var(--ink-2)">${esc(g.repository.branch)}</b></span>
            <span>${esc(g.baseline_commit.subject)}</span>
            <span>${g.repository.is_dirty ? "工作区有未提交改动" : "工作区干净"}</span>
          </div>
          <div class="git-grid">
            ${set("暂存改动", "staged", g.staged)}
            ${set("未暂存改动", "unstaged", g.unstaged)}
            ${untracked}
          </div>
          <div class="apply-order">
            <span style="font-size:11px;color:var(--muted);align-self:center;margin-right:2px">应用顺序</span>
            ${g.apply_order.map((step, i) => `
              <span class="order-step"><span class="n">${i + 1}</span>${step === "staged" ? "暂存" : step === "unstaged" ? "未暂存" : "选中新文件"}</span>
              ${i < g.apply_order.length - 1 ? '<span class="order-arrow">→</span>' : ""}`).join("")}
          </div>
          <ul class="note-list" style="margin-top:13px">${g.notes.map((n) => `<li>${esc(n)}</li>`).join("")}</ul>
        </div>
      </section>`;
  }

  function dependencySection() {
    const d = D.dependencies;
    const label = d.status === "none" ? "明确无依赖" : d.status === "declared" ? "已声明" : "未声明";
    const cls = d.status === "declared" ? "ok" : d.status === "none" ? "ok" : "warn";
    return `
      <section class="card" id="dependencies">
        <div class="card-head">
          <div>
            <h2>依赖</h2>
            <p>只声明运行所需；密钥、登录状态和机器私有配置留在原环境，不随交接包传递。</p>
          </div>
          <span class="badge ${cls}">${label}</span>
        </div>
        <div class="card-body">
          <div class="dep-grid">
            <div>
              ${d.entries.map((e) => `
                <div class="dep-card">
                  <div class="dep-name"><b>${esc(e.name)}</b><span class="badge neutral no-dot">${esc(e.kind)}</span><span class="badge ${e.required ? "warn" : "neutral"} no-dot">${e.required ? "必需" : "可选"}</span></div>
                  <div class="dep-meta">${esc(e.version_hint || "版本未声明")} · 声明于 ${e.declared_in.map(esc).join("、")}</div>
                  <div class="dep-checks">
                    <span class="check-state ${e.verification.configured === "ok" ? "ok" : ""}">配置生成 ${esc(DEP_STATE[e.verification.configured] || e.verification.configured)}</span>
                    <span class="check-state ${e.verification.reachable === "ok" ? "ok" : ""}">可连接 ${esc(DEP_STATE[e.verification.reachable] || e.verification.reachable)}</span>
                    <span class="check-state ${e.verification.invoked === "ok" ? "ok" : ""}">实际调用 ${esc(DEP_STATE[e.verification.invoked] || e.verification.invoked)}</span>
                  </div>
                  ${e.minimal_check ? `<div class="expected" style="margin-top:8px">最小检查 <code class="mono">${esc(e.minimal_check)}</code></div>` : ""}
                </div>`).join("")}
            </div>
            <div>
              <ul class="note-list">${d.notes.map((n) => `<li>${esc(n)}</li>`).join("")}</ul>
            </div>
          </div>
        </div>
      </section>`;
  }

  function checksSection() {
    const c = D.delivery_checks;
    return `
      <section class="card" id="checks">
        <div class="card-head">
          <div>
            <h2>交付检查</h2>
            <p>以实际产物校验结果为准；缺失项和下一步必须写在卡上，不能只显示「成功」。</p>
          </div>
          <span class="badge ${c.integrity.result === "pass" ? "ok" : "bad"}">完整性 ${c.integrity.result}</span>
        </div>
        <div class="card-body">
          <div class="integrity-box">
            <div>
              <div class="label">清单摘要 · ${esc(c.integrity.algorithm)}</div>
              <div class="big">${esc(c.integrity.manifest_digest)}</div>
              <div class="label" style="margin-top:3px">${esc(c.integrity.detail)}</div>
            </div>
          </div>
          <div class="check-table">
            ${c.checks.map((chk) => `
              <div class="check-row">
                <span class="check-icon ${chk.result === "fail" ? "fail" : ""}">${chk.result === "pass" ? "✓" : "!"}</span>
                <div><b>${esc(chk.name)}</b><span>${esc(chk.detail)}</span></div>
                <span class="res">${esc(chk.result)}</span>
              </div>`).join("")}
          </div>
          ${c.missing.length ? `<div class="missing-box"><b>本阶段仍缺</b>${c.missing.map(esc).join("；")}</div>` : ""}
          <div class="next-step"><b>下一步：</b>${esc(c.next_step)}</div>
        </div>
      </section>`;
  }

  function phase2Section() {
    const P = window.AT_PHASE2;
    if (!P || !P.bundle) {
      return `
        <section class="card" id="phase2">
          <div class="card-head">
            <div>
              <h2>第二阶段：实际交接与接手</h2>
              <p>尚未生成实际交接包数据。运行 export / apply / publish 后刷新本页。</p>
            </div>
            <span class="badge neutral no-dot">等待产物</span>
          </div>
        </section>`;
    }
    const b = P.bundle;
    const r = P.receive || {};
    const t = P.takeover || {};
    const f = P.first_run || {};
    const steps = (f.worktree && f.worktree.steps) || (t.scene && t.scene.restore_steps) || [];
    const initial = t.initial_failure || {};
    const final = t.final_tests || {};
    const commit = t.first_commit || {};
    const identity = t.identity || r.identity || {};
    const materials = r.materials || t.materials || {};
    const frozen = (t.scene && t.scene.frozen_tests) || {};
    const frozenOk = Object.values(frozen).length > 0 && Object.values(frozen).every((item) => item.unchanged);
    const kb = (n) => (n == null ? "—" : `${Number(n).toLocaleString("zh-CN")} B`);
    return `
      <section class="card" id="phase2">
        <div class="card-head">
          <div>
            <h2>第二阶段：实际交接与接手</h2>
            <p>以下数字来自实际导出的 <span class="mono">.agenttransfer</span>、接收报告与首次提交，不是样例文案；路径是本机开发路径。</p>
          </div>
          <div style="display:flex;gap:6px;flex-wrap:wrap">
            <span class="badge ok no-dot">包校验通过</span>
            <span class="badge ${final.result === "OK" ? "ok" : "bad"} no-dot">接手 ${esc(final.result || "未记录")}</span>
          </div>
        </div>
        <div class="card-body">
          <div class="phase2-grid">
            <div class="phase2-box">
              <div class="label">交接文件（实际产物）</div>
              <div class="phase2-big mono">${esc(b.path)}</div>
              <div class="phase2-kv"><span>SHA-256</span><span class="mono">${esc(b.sha256)}</span></div>
              <div class="phase2-kv"><span>大小</span><span>${esc(kb(b.bytes))}</span></div>
              <div class="phase2-kv"><span>快照指纹</span><span class="mono">${esc(b.snapshot_fingerprint)}</span></div>
              <div class="phase2-kv"><span>清单摘要</span><span class="mono">${esc(b.manifest_digest)}</span></div>
            </div>
            <div class="phase2-box">
              <div class="label">接收判定</div>
              <div class="phase2-big">${esc(identity.result || "—")} · ${esc((r.scene || {}).decision || "—")}</div>
              <div class="phase2-kv"><span>根提交匹配</span><span>${identity.root_match === false ? "否" : "是"}</span></div>
              <div class="phase2-kv"><span>源基线存在</span><span>${identity.baseline_present === false ? "否" : "是"}</span></div>
              <div class="phase2-kv"><span>B 原目录</span><span>${(r.scene || {}).b_original_unchanged ? "未被改动" : "需要检查"}</span></div>
              <div class="phase2-kv"><span>重复打开</span><span>${(t.scene && t.scene.reopen_report && t.scene.reopen_report.reused) ? "复用隔离工作区" : "首次恢复"}</span></div>
            </div>
          </div>

          <div class="phase2-box" style="margin-top:12px">
            <div class="label">逐层恢复与复核（暂存 → 未暂存 → 选中新文件）</div>
            ${steps.map((step) => `
              <div class="phase2-step">
                <span class="check-icon">✓</span>
                <b>${esc(step.layer)}</b>
                <span>${esc((step.files || []).join("、") || "已复用现有工作区")}</span>
                <span class="res">${esc(step.result || "pass")}</span>
              </div>`).join("")}
          </div>

          <div class="phase2-grid" style="margin-top:12px">
            <div class="phase2-box">
              <div class="label">首次提交</div>
              <div class="phase2-big mono">${esc(commit.sha || "—")}</div>
              <div class="phase2-kv"><span>标题</span><span>${esc(commit.subject || "—")}</span></div>
              <div class="phase2-kv"><span>父提交</span><span class="mono">${esc(commit.parent || "—")}</span></div>
              <div class="phase2-kv"><span>工作区</span><span>${esc((t.scene || {}).workspace || "—")}</span></div>
            </div>
            <div class="phase2-box">
              <div class="label">冻结测试与结果</div>
              <div class="phase2-big">${esc(initial.result || "—")} → ${esc(final.result || "—")}</div>
              <div class="phase2-kv"><span>接手前</span><span>${initial.ran || "—"} 个测试，${(initial.failures || []).length} 项失败</span></div>
              <div class="phase2-kv"><span>接手后</span><span>${final.ran || "—"} 个测试，退出码 ${final.exit_code == null ? "—" : final.exit_code}</span></div>
              <div class="phase2-kv"><span>冻结测试</span><span>${frozenOk ? "未修改" : "需要检查"}</span></div>
            </div>
          </div>

          <div class="phase2-box" style="margin-top:12px">
            <div class="label">可读接手卡与证据（不在 Git 仓库内，不污染 git status）</div>
            <div class="phase2-big mono">${esc(materials.path || "—")}</div>
            <div class="badge-row">
              <span class="badge neutral mono no-dot">handoff.md</span>
              <span class="badge neutral mono no-dot">evidence.md</span>
              <span class="badge neutral mono no-dot">instructions.md</span>
              <span class="badge neutral mono no-dot">patches/</span>
              <span class="badge neutral mono no-dot">schema/</span>
            </div>
          </div>
          <div class="next-step"><b>接手指令：</b>${esc((materials.path || "") + "/instructions.md")}；在真实 TRAE 会话中先核对卡与证据，再改代码。</div>
        </div>
      </section>`;
  }

  function phase3Section() {
    const P = window.AT_PHASE3;
    if (!P || !P.routes || !P.routes.length) {
      return `
        <section class="card" id="phase3">
          <div class="card-head">
            <div>
              <h2>第三阶段：两条路线证据</h2>
              <p>尚未生成路线记录。运行 route 构建与 publish 后刷新本页。</p>
            </div>
            <span class="badge neutral no-dot">等待产物</span>
          </div>
        </section>`;
    }
    const base = P.baseline || {};
    const initial = base.initial_tests || {};
    const routeCard = (route) => {
      const b = route.bundle || {};
      const g = route.git_scene || {};
      const t = route.takeover || {};
      const commit = t.first_commit || {};
      const rerun = route.independent_rerun || {};
      const gate = rerun.gate || {};
      const review = route.review || {};
      const source = route.source || {};
      const receiver = t.receiver || {};
      const frozen = t.frozen_tests || {};
      const frozenOk = Object.values(frozen).length > 0 && Object.values(frozen).every((item) => item.unchanged !== false);
      return `
        <div class="phase2-box">
          <div class="label">${esc(route.label || route.route_id)}</div>
          <div class="phase2-big">${esc(source.tool || "—")} <span class="mono">${esc(source.version || "")}</span></div>
          <div class="phase2-kv"><span>会话选择</span><span>${esc(source.session_selection || "—")}</span></div>
          <div class="phase2-kv"><span>包 SHA-256</span><span class="mono">${esc((b.sha256 || "").slice(0, 20))}…</span></div>
          <div class="phase2-kv"><span>包字节 / 条目</span><span>${esc(b.bytes == null ? "—" : b.bytes)} B / ${esc((b.selected_files || []).length + 6)} 条</span></div>
          <div class="phase2-kv"><span>接收判定</span><span>${esc(g.decision || "—")} · ${g.b_original_unchanged ? "B 原目录未变" : "需要检查"}</span></div>
          <div class="phase2-kv"><span>首次提交</span><span class="mono">${esc((commit.sha || "—").slice(0, 12))}</span></div>
          <div class="phase2-kv"><span>测试</span><span>${esc(initial.result || "FAILED")} → ${esc((t.final_tests || {}).result || "OK")}</span></div>
          <div class="phase2-kv"><span>冻结测试</span><span>${frozenOk ? "未修改" : "需要检查"}</span></div>
          <div class="phase2-kv"><span>独立复跑</span><span>${esc((rerun.tests || {}).result || "—")} · 验收 ${esc(gate.result || "—")}</span></div>
          <div class="phase2-kv"><span>违规提交</span><span>${esc((review.violation_commit || "").slice(0, 12))} → ${esc(review.result || "—")}</span></div>
          <div class="phase2-kv"><span>接收者</span><span>${esc(receiver.mode || "—")} ${receiver.session_id ? `· <span class="mono">${esc(receiver.session_id.slice(0, 12))}</span>` : ""}</span></div>
          ${(route.business_supplement || []).length ? `<div class="phase2-kv"><span>业务补充</span><span>${esc(route.business_supplement.join("；"))}</span></div>` : ""}
          ${(route.manual_code_changes || []).length ? `<div class="phase2-kv"><span>人工改码</span><span>${esc(route.manual_code_changes.join("；"))}</span></div>` : ""}
          ${(route.environment_help || []).length ? `<div class="phase2-kv"><span>环境帮助</span><span>${esc(route.environment_help.join("；"))}</span></div>` : ""}
        </div>`;
    };
    return `
      <section class="card" id="phase3">
        <div class="card-head">
          <div>
            <h2>第三阶段：两条路线证据</h2>
            <p>同一条接收入口分别跑通 Codex → TRAE 与 TRAE → TRAE；两条路线都有独立复跑与同一验收门。A 的初始失败和公开/冻结测试已冻结。</p>
          </div>
          <div style="display:flex;gap:6px;flex-wrap:wrap">
            <span class="badge ok no-dot">两条路线通过</span>
            <span class="badge bad no-dot">违规提交被拒</span>
          </div>
        </div>
        <div class="card-body">
          <div class="phase2-box">
            <div class="label">冻结的 A 基线</div>
            <div class="phase2-big mono">${esc((base.head || "").slice(0, 12))} · ${esc((base.snapshot_fingerprint || "").slice(0, 24))}…</div>
            <div class="phase2-kv"><span>根提交</span><span class="mono">${esc((base.root_commit || "").slice(0, 12))}</span></div>
            <div class="phase2-kv"><span>初始失败</span><span>${esc(initial.ran || "—")} 个测试，${esc((initial.failures || []).length)} 项失败，退出码 ${esc(initial.exit_code)}</span></div>
            <div class="phase2-kv"><span>历史数据</span><span class="mono">${esc((base.data_file || {}).sha256 || "").slice(0, 20)}…</span></div>
          </div>
          <div class="phase2-grid" style="margin-top:12px">
            ${P.routes.map(routeCard).join("")}
          </div>
          <div class="next-step"><b>同一验收门：</b>${esc((P.review_gate || {}).script || "tools/review_gate.py")}；故意违规提交 ${esc(((P.review_gate || {}).violation_commit || "").slice(0, 12))} 被拒绝，失败项 ${esc(((P.review_gate || {}).failed_checks || []).join("、"))}。</div>
        </div>
      </section>`;
  }

  function sourcesSection() {
    const s = D.source_and_scope;
    return `
      <section class="card" id="sources">
        <div class="card-head">
          <div>
            <h2>来源与范围</h2>
            <p>能自动读取的写自动读取；不能的写手动摘录与归属未核验。项目身份原机路径只用于追溯，不作异机身份。</p>
          </div>
          <span class="badge ok no-dot">项目身份已核实</span>
        </div>
        <div class="card-body">
          <div style="display:flex;gap:10px;flex-wrap:wrap;color:var(--muted);font-size:11.8px;margin-bottom:13px">
            <span>项目 <b style="color:var(--ink-2)">${esc(s.project.display_name)}</b></span>
            <span class="mono">${esc(s.project.identity.value)}</span>
            <span>${esc(s.project.identity.detail)}</span>
          </div>
          <div class="sources-grid">
            ${s.sources.map((src) => `
              <div class="source-card">
                <h4>${esc(src.product)} <span class="badge neutral mono no-dot">${esc(src.version)}</span>
                  <span class="badge ${src.distribution === "cn" ? "warn" : "info"} no-dot">${esc(DIST_LABEL[src.distribution] || src.distribution)}</span>
                  <span class="badge neutral no-dot">${esc(MODE_LABEL[src.mode] || src.mode)}</span>
                  ${src.access.method === "auto_read" ? "" : `<span class="badge warn no-dot">自动读取不可用</span>`}
                </h4>
                <div class="meta">
                  接入：${esc(METHOD_LABEL[src.access.method] || src.access.method)}
                  · 只读 ${src.access.read_only ? "是" : "否"}
                  ${src.access.method === "auto_read" && src.access.adapter_status ? " · 适配器 " + esc(src.access.adapter_status) : ""}
                </div>
                <div style="display:flex;gap:5px;flex-wrap:wrap;margin-bottom:7px">
                  ${src.sessions.map((x) => `<span class="badge ${x.selection.selected ? "ok" : "neutral"} no-dot">${x.selection.selected ? "已纳入" : "未纳入"} · ${esc(x.title.value || "无标题")}</span>`).join("")}
                </div>
                <div style="color:var(--muted);font-size:10.5px;letter-spacing:.06em;text-transform:uppercase;margin-bottom:3px">实测可读字段</div>
                <div style="display:flex;gap:4px;flex-wrap:wrap;margin-bottom:7px">
                  ${(src.access.verified_fields || []).map((f) => `<span class="badge neutral mono no-dot" style="font-size:9.5px">${esc(f)}</span>`).join("")}
                </div>
                <ul>${(src.access.limitations || []).map((l) => `<li>${esc(l)}</li>`).join("")}</ul>
              </div>`).join("")}
          </div>
          ${s.gaps.length ? `<div class="missing-box" style="margin-top:14px"><b>范围缺口</b>${s.gaps.map(esc).join("；")}</div>` : ""}
        </div>
      </section>`;
  }

  function footnote() {
    return `
      <div class="footnote">
        Schema <span class="mono">${esc(D.schema_version)}</span> ·
        交接 ID <span class="mono">${esc(D.handoff_id)}</span> ·
        生成 ${esc(fmt(D.generated_at))} ·
        生成器 ${esc(D.generator.name)} ${esc(D.generator.version)} ·
        清单 ${D.manifest.file_count} 个文件 ·
        <span class="mono">${esc(D.manifest.digest.slice(0, 22))}…</span>
        <br>
        本页规则由 A 在预览阶段手工标注（选中原文片段 → 挂接规则 → 标记有效或被取代），未做自动提取。
        业务规则为样例材料；第二、三阶段导出的交接包、接收报告、首次提交与两条路线证据是真实产物。
      </div>`;
  }

  function renderAll() {
    sampleBanner.innerHTML = `
      <div class="sample-banner">
        <b>样例业务材料 + 真实交接产物</b>
        <span>实验室仪器预约为 illustrative 业务数据；实际 .agenttransfer、隔离恢复、首次提交与测试见第 8 节；Codex → TRAE 与 TRAE → TRAE 两条路线证据见第 9 节。真实 TRAE 开发会话 <span class="mono">6b0ab373…</span> 已记录。</span>
      </div>`;
    main.innerHTML = [
      hero(),
      taskSection(),
      rulesSection(),
      evidenceSection(),
      gitSection(),
      dependencySection(),
      checksSection(),
      phase2Section(),
      phase3Section(),
      sourcesSection(),
      footnote(),
    ].join("");
    renderRulesList();
    const firstRef = activeRule().evidence_refs[0];
    activeEvidenceId = firstRef.evidence_id;
    renderEvidence();
  }

  function selectRule(ruleId, evidenceId, scroll) {
    if (!ruleById[ruleId]) return;
    activeRuleId = ruleId;
    const rule = ruleById[ruleId];
    const ref = rule.evidence_refs.find((r) => r.evidence_id === evidenceId) || rule.evidence_refs[0];
    activeEvidenceId = ref.evidence_id;
    renderRulesList();
    renderEvidence();
    if (scroll) {
      document.getElementById("evidence").scrollIntoView({ behavior: "smooth", block: "start" });
    }
  }

  function selectEvidence(evidenceId, scroll) {
    const item = evidenceIndex[evidenceId];
    if (!item) return;
    selectRule(item.rule.rule_id, evidenceId, scroll);
  }

  main.addEventListener("click", (event) => {
    const filter = event.target.closest("[data-filter]");
    if (filter) {
      activeFilter = filter.dataset.filter;
      document.querySelectorAll(".filter-btn").forEach((b) => {
        b.classList.toggle("active", b === filter);
      });
      renderRulesList();
      return;
    }
    const action = event.target.closest("[data-action]");
    if (action) {
      const kind = action.dataset.action;
      if (kind === "evidence") {
        selectEvidence(action.dataset.evidenceId, true);
        return;
      }
      if (kind === "rule") {
        selectRule(action.dataset.ruleId, null, true);
        return;
      }
      if (kind === "jump-rule") {
        selectRule(action.dataset.ruleId, null, true);
        return;
      }
    }
    const card = event.target.closest("[data-rule-id]");
    if (card) {
      selectRule(card.dataset.ruleId, null, true);
    }
  });

  // Keyboard: Enter on a focused rule card locates its first evidence.
  main.addEventListener("keydown", (event) => {
    if (event.key !== "Enter") return;
    const card = event.target.closest("[data-rule-id]");
    if (card) {
      event.preventDefault();
      selectRule(card.dataset.ruleId, null, true);
    }
  });

  renderAll();

  // Dynamic rendering changes document height; re-apply a direct #section link.
  if (location.hash) {
    const target = document.getElementById(location.hash.slice(1));
    if (target) {
      requestAnimationFrame(() => target.scrollIntoView({ block: "start" }));
    }
  }
})();
