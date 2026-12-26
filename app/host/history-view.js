/* AgentTransfer shared handoff history view.
 * Used by both the default workbench (/legacy) and the console (/console.html)
 * without starting host.js and console.js in the same document.
 * Reads only the existing unified/transfers, unified/activity and unified/projects APIs.
 */
(function () {
  "use strict";

  const TOKEN = (document.querySelector('meta[name="at-token"]') || {}).content || "";

  const esc = (value) =>
    String(value == null ? "" : value).replace(/[&<>"']/g, (ch) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[ch]));

  const fmtNum = (value) => Number(value || 0).toLocaleString("zh-CN");

  const parseTime = (value) => {
    if (!value) return null;
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? null : date;
  };

  const fmtFullTime = (value) => {
    if (!value) return "时间未记录";
    const date = parseTime(value);
    if (!date) return String(value);
    return date.toLocaleString("zh-CN", { hour12: false });
  };

  const fmtRecentTime = (value) => {
    const date = parseTime(value);
    if (!date) return value ? String(value) : "时间未记录";
    const now = new Date();
    const diff = now.getTime() - date.getTime();
    if (diff >= 0 && diff < 60 * 1000) return "刚刚";
    if (diff >= 0 && diff < 60 * 60 * 1000) return Math.floor(diff / 60000) + " 分钟前";
    const pad = (n) => String(n).padStart(2, "0");
    const sameDay = date.getFullYear() === now.getFullYear() &&
      date.getMonth() === now.getMonth() && date.getDate() === now.getDate();
    if (sameDay) return "今天 " + pad(date.getHours()) + ":" + pad(date.getMinutes());
    const yesterday = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1);
    const isYesterday = date.getFullYear() === yesterday.getFullYear() &&
      date.getMonth() === yesterday.getMonth() && date.getDate() === yesterday.getDate();
    if (isYesterday) return "昨天 " + pad(date.getHours()) + ":" + pad(date.getMinutes());
    if (date.getFullYear() === now.getFullYear()) {
      return pad(date.getMonth() + 1) + "-" + pad(date.getDate());
    }
    return date.getFullYear() + "-" + pad(date.getMonth() + 1) + "-" + pad(date.getDate());
  };

  const TOOL_LABELS = {
    codex: "Codex",
    claude: "Claude Code",
    claude_code: "Claude Code",
    trae: "TRAE",
    imported: "导入的会话",
    mixed: "多来源",
    portable: "便携包",
    database: "本地记录库",
    config: "配置",
    paste: "粘贴的对话",
    legacy: "旧格式交接包",
    trae_workspace: "TRAE",
    claude_workspace: "Claude Code",
    codex_thread: "Codex 新线程",
    generic: "仅导出材料",
  };

  const toolLabel = (value) => {
    const key = String(value || "").trim();
    if (!key) return "";
    return TOOL_LABELS[key] || key;
  };

  const SCOPE_LABELS = {
    context: "上下文交接包",
    incremental: "增量交接包",
    full_project: "完整项目包",
  };

  const TRANSFER_KIND_META = {
    export_sessions: { label: "导出会话", fallback: "导出会话上下文包", category: "give" },
    import_sessions: { label: "导入会话", fallback: "导入会话上下文包", category: "receive" },
    switch_tool: { label: "交出", fallback: "跨工具一键切换", category: "give" },
    portable_package: { label: "交出", fallback: "生成通用交接包", category: "give" },
    portable_restore: { label: "接手", fallback: "跨设备恢复交接包", category: "receive" },
    db_maintenance: { label: "维护", fallback: "本地记录维护", category: "other" },
    config_backup: { label: "维护", fallback: "配置备份与回滚", category: "other" },
  };

  const ACTIVITY_META = {
    "send/export": { label: "交出", category: "give" },
    "receive/apply": { label: "接手", category: "receive" },
    "passport/detach-start": { label: "交出", category: "give" },
    "passport/attach": { label: "接手", category: "receive" },
    "unified/export-sessions": { label: "导出会话", category: "give" },
    "unified/import-sessions": { label: "导入会话", category: "receive" },
    "unified/switch-run": { label: "交出", category: "give" },
    "unified/portable-create": { label: "交出", category: "give" },
    "unified/portable-restore": { label: "接手", category: "receive" },
    "portable/upload": { label: "接手", category: "receive" },
    "unified/scan": { label: "扫描", category: "other" },
  };

  function normalizeStatus(raw) {
    const value = String(raw == null ? "" : raw).trim();
    const key = value.toLowerCase();
    if (["success", "succeeded", "ok", "completed", "complete"].includes(key)) {
      return { key: "completed", label: "已完成", tone: "ok", filter: "success" };
    }
    if (["failed", "fail", "error"].includes(key)) {
      return { key: "failed", label: "已失败", tone: "bad", filter: "failed" };
    }
    if (["cancelled", "canceled"].includes(key)) {
      return { key: "cancelled", label: "已取消", tone: "warn", filter: "failed" };
    }
    if (["pending_confirmation", "pending_confirm"].includes(key)) {
      return { key: "pending", label: "待确认", tone: "warn", filter: "running" };
    }
    if (["running", "queued", "pending", "in_progress", "processing"].includes(key)) {
      return { key: "running", label: "处理中", tone: "info", filter: "running" };
    }
    if (["partial", "degraded"].includes(key)) {
      return { key: "partial", label: "部分完成", tone: "warn", filter: "failed" };
    }
    if (!value) return { key: "unknown", label: "状态未记录", tone: "neutral", filter: "unknown" };
    return { key: "unknown", label: value, tone: "neutral", filter: "unknown" };
  }

  function errorText(error) {
    if (!error) return "";
    if (typeof error === "string") return error;
    if (typeof error === "object") {
      return String(error.message || error.type || error.code || "");
    }
    return String(error);
  }

  function pathToString(value) {
    if (typeof value === "string") return value.trim();
    if (Array.isArray(value)) {
      const first = value.find((item) => typeof item === "string" && item.trim());
      return first ? first.trim() : "";
    }
    return "";
  }

  function pickPath(detail, fields) {
    for (const field of fields) {
      const value = pathToString(detail[field]);
      if (value) return value;
    }
    return "";
  }

  function looksLikePath(value) {
    const text = String(value || "").trim();
    if (!text) return false;
    return /[\\/]/.test(text) || /^[A-Za-z]:/.test(text) || /\.(json|agentpassport|zip|jsonl)$/i.test(text);
  }

  function buildTransferSummary(kind, detail, status) {
    const totals = detail.totals && typeof detail.totals === "object" ? detail.totals : {};
    const parts = [];
    if (kind === "export_sessions") {
      const sessions = Number(totals.sessions || (Array.isArray(detail.session_ids) ? detail.session_ids.length : 0));
      const messages = Number(totals.messages || 0);
      const tools = Number(totals.tool_calls || 0);
      if (sessions || messages) {
        parts.push("导出 " + fmtNum(sessions) + " 个会话");
        if (messages) parts.push(fmtNum(messages) + " 条消息");
        if (tools) parts.push(fmtNum(tools) + " 次工具调用");
      }
    } else if (kind === "import_sessions") {
      const input = totals.input_sessions != null ? Number(totals.input_sessions) : null;
      const imported = totals.imported_sessions != null
        ? Number(totals.imported_sessions)
        : (Array.isArray(detail.imported_session_ids) ? detail.imported_session_ids.length : 0);
      const skipped = totals.skipped_sessions != null ? Number(totals.skipped_sessions) : null;
      if (input != null) parts.push("读取 " + fmtNum(input) + " 个会话");
      if (imported || input != null) parts.push("导入 " + fmtNum(imported) + " 个会话");
      if (skipped) parts.push("跳过 " + fmtNum(skipped) + " 个");
      if (totals.messages) parts.push(fmtNum(totals.messages) + " 条消息");
    } else if (kind === "switch_tool") {
      if (detail.direction_label) parts.push(detail.direction_label);
      if (detail.automation_label) parts.push(detail.automation_label);
      if (detail.degraded) parts.push("已降级");
      if (detail.fallback_reason) parts.push("原因：" + String(detail.fallback_reason));
    } else if (kind === "portable_package") {
      const scope = SCOPE_LABELS[detail.scope] || detail.scope || "";
      if (scope) parts.push(scope);
      if (detail.sessions != null) parts.push("会话 " + fmtNum(detail.sessions));
      if (detail.snapshot_files != null) parts.push("文件 " + fmtNum(detail.snapshot_files));
    } else if (kind === "portable_restore") {
      const scope = SCOPE_LABELS[detail.scope] || detail.scope || "";
      if (scope) parts.push(scope);
      if (detail.git_restored === true) parts.push("已恢复代码修改");
      if (detail.acceptance_overall) parts.push("验收：" + String(detail.acceptance_overall));
      if (detail.run_project_checks === true) parts.push("已运行检查命令");
    } else {
      if (detail.action) parts.push(String(detail.action));
      if (detail.label) parts.push(String(detail.label));
    }
    const failure = errorText(detail.error);
    if (failure && (status.key === "failed" || status.key === "cancelled")) {
      parts.push("原因：" + failure);
    }
    if (!parts.length) return status.key === "failed" || status.key === "cancelled" ? (failure || "未完成") : "结果未记录";
    return parts.join(" · ");
  }

  function normalizeTransfer(item, projectsById, logPath) {
    const detail = item.detail && typeof item.detail === "object" ? item.detail : {};
    const kind = String(item.kind || detail.kind || "transfer");
    const meta = TRANSFER_KIND_META[kind] || {
      label: "其他", fallback: item.kind_label || kind, category: "other",
    };
    const status = normalizeStatus(item.status);
    const projectId = item.project_id || null;
    const projectName = (projectId && projectsById[projectId]) || detail.project_name ||
      (detail.project && detail.project.name) || "";
    let sourceTool = "";
    let targetTool = "";
    if (kind === "switch_tool") {
      sourceTool = item.source ? toolLabel(item.source) : "";
      targetTool = item.target ? toolLabel(item.target) : "";
    } else if (kind === "portable_package" || kind === "export_sessions") {
      sourceTool = item.source ? toolLabel(item.source) : "";
    } else if (item.source === "database" || item.source === "config") {
      sourceTool = toolLabel(item.source);
    }
    let path = "";
    if (kind === "export_sessions") path = pickPath(detail, ["out_path", "path"]);
    else if (kind === "import_sessions") path = pickPath(detail, ["path", "out_path"]);
    else if (kind === "switch_tool") path = pickPath(detail, ["workspace", "materials_dir", "output_dir", "passport_path", "handoff_file"]);
    else if (kind === "portable_package") path = pickPath(detail, ["package_path", "out_path"]);
    else if (kind === "portable_restore") path = pickPath(detail, ["workspace", "materials_dir", "target_dir", "result_path", "package_path"]);
    else path = pickPath(detail, ["out_path", "path", "package_path", "workspace", "materials_dir", "output_dir", "result_path"]);
    if (!path && kind !== "switch_tool" && looksLikePath(item.target)) path = String(item.target).trim();
    const totals = detail.totals && typeof detail.totals === "object" ? detail.totals : {};
    const sessionCount = totals.sessions != null ? Number(totals.sessions)
      : (kind === "import_sessions" && totals.imported_sessions != null ? Number(totals.imported_sessions)
        : (Array.isArray(detail.session_ids) ? detail.session_ids.length : null));
    const messageCount = totals.messages != null ? Number(totals.messages)
      : (detail.messages != null ? Number(detail.messages) : null);
    const fillable = (kind === "export_sessions" || kind === "import_sessions") &&
      status.key === "completed" && !!path && /\.json$/i.test(path);
    const sessionTitle = String(detail.session_title || detail.sessionTitle || detail.display_name || "").trim();
    const pathValues = [];
    [detail.out_path, detail.path, detail.workspace, detail.materials_dir, detail.output_dir, detail.result_path, detail.package_path, detail.handoff_file]
      .forEach((value) => { if (typeof value === "string" && value.trim()) pathValues.push(value.trim()); });
    return {
      id: "unified:" + String(item.id || Math.random().toString(36).slice(2)),
      flow: "unified",
      flowLabel: "统一工作台",
      project: projectName,
      projectNote: projectName ? "" : "项目未记录",
      sessionTitle: sessionTitle,
      pathValues: pathValues,
      projectId: projectId || "",
      kind: kind,
      kindRaw: item.kind || kind,
      kindLabel: meta.fallback || item.kind_label || kind,
      category: meta.category,
      directionLabel: meta.label,
      sourceTool: sourceTool,
      targetTool: targetTool,
      status: status,
      time: item.created_at || item.updated_at || "",
      summary: buildTransferSummary(kind, detail, status),
      failureReason: status.key === "failed" || status.key === "cancelled" ? errorText(detail.error) : "",
      path: path,
      sessionCount: sessionCount,
      messageCount: messageCount,
      canFillImport: fillable,
      pathLabel: kind === "import_sessions" ? "导入文件位置" : "输出位置",
      technical: {
        taskType: kind,
        taskId: item.id || "",
        jobId: detail.job_id || detail.switch_id || detail.package_id || detail.restore_id || "",
        logPath: logPath || "",
        sha256: detail.sha256 || detail.package_sha256 || "",
        errorCode: detail.error && typeof detail.error === "object" ? (detail.error.code || detail.error.type || "") : "",
        errorObject: detail.error || null,
        params: detail,
        raw: item,
      },
    };
  }

  function normalizeActivity(item, logPath) {
    const action = String(item.action || "");
    const meta = ACTIVITY_META[action] || { label: "其他", category: "other" };
    const history = item.history && typeof item.history === "object" ? item.history : null;
    const status = normalizeStatus(history ? history.status : item.result);
    const detailText = typeof item.detail === "string" ? item.detail
      : (item.detail && typeof item.detail === "object" ? (item.detail.message || JSON.stringify(item.detail)) : "");
    const isLegacy = item.legacy !== false;
    const counts = (history && history.counts && typeof history.counts === "object") ? history.counts : {};
    const paths = (history && history.paths && typeof history.paths === "object") ? history.paths : {};
    const project = history ? String(history.project_name || history.project || "") : "";
    const projectNote = history
      ? String(history.project_note || (project ? "" : "项目名称未记录"))
      : "旧记录未保存项目名";
    const sessionTitle = history ? String(history.session_title || "") : "";
    const sourceTool = history ? toolLabel(history.source_tool) : "";
    const targetTool = history ? toolLabel(history.target_tool) : "";
    const isDetach = action === "passport/detach-start";
    const isAttach = action === "passport/attach";
    let path = "";
    let pathLabel = "相关路径";
    let openLabel = "打开所在文件夹";
    if (history) {
      if (isDetach) {
        path = pathToString(paths.passport) || pathToString(paths.output);
        pathLabel = "交接包位置";
        openLabel = "打开交接包目录";
      } else if (isAttach) {
        if (pathToString(paths.workspace)) {
          path = pathToString(paths.workspace);
          pathLabel = "实际工作区";
          openLabel = "打开工作区";
        } else if (pathToString(paths.materials)) {
          path = pathToString(paths.materials);
          pathLabel = "材料目录";
          openLabel = "打开材料目录";
        }
      } else {
        path = pathToString(paths.output) || pathToString(paths.passport);
      }
    } else {
      path = pathToString(item.path);
      pathLabel = "相关路径（旧记录）";
    }
    let hasUsableOutput = false;
    if (status.key === "completed") {
      if (isDetach) {
        hasUsableOutput = !!history && !!path;
      } else if (isAttach) {
        hasUsableOutput = !!history && !!(pathToString(paths.workspace) || pathToString(paths.materials));
      } else {
        hasUsableOutput = !!path;
      }
    }
    const fillable = !isLegacy && ["unified/export-sessions", "unified/import-sessions"].includes(action) &&
      status.key === "completed" && !!path && /\.json$/i.test(path);
    const elapsed = /^(\d+)ms$/.exec(detailText.trim());
    let summary = "";
    if (history) {
      summary = String(history.summary || "").trim();
    } else if (status.key === "completed") {
      const label = meta.category === "give" ? "已生成交接包" : meta.category === "receive" ? "已完成接手" : "已完成";
      summary = label;
    } else if (status.key === "failed") {
      summary = "未完成，详情见技术详情";
    } else if (status.key === "cancelled") {
      summary = "已取消";
    } else {
      summary = status.label || "结果未记录";
    }
    const failureReason = status.key === "failed" || status.key === "cancelled"
      ? (history ? (history.error_code || summary) : "未完成，详情见技术详情")
      : "";
    const pathValues = Object.keys(paths).map((key) => pathToString(paths[key])).filter(Boolean);
    return {
      id: "activity:" + String(item.at || "") + ":" + action + ":" + String(path || item.detail || "").slice(0, 24),
      flow: isLegacy ? "legacy" : "unified",
      flowLabel: isLegacy ? "原有交接工作台" : "统一工作台",
      project: project,
      projectNote: projectNote,
      sessionTitle: sessionTitle,
      projectId: "",
      kind: action,
      kindRaw: action,
      kindLabel: item.action_label || action,
      category: meta.category,
      directionLabel: meta.label,
      sourceTool: sourceTool,
      targetTool: targetTool,
      status: status,
      time: item.at || "",
      summary: summary,
      failureReason: failureReason,
      path: path,
      pathOpenable: hasUsableOutput,
      openLabel: openLabel,
      paths: paths,
      pathValues: pathValues,
      sessionCount: counts.sessions != null ? Number(counts.sessions) : null,
      messageCount: counts.messages != null ? Number(counts.messages) : null,
      toolRecordCount: counts.tool_records != null ? Number(counts.tool_records) : null,
      canFillImport: fillable,
      pathLabel: pathLabel,
      technical: {
        taskType: action,
        taskId: "",
        jobId: "",
        logPath: logPath || "",
        sha256: "",
        errorCode: history ? (history.error_code || "") : "",
        errorObject: null,
        durationMs: elapsed ? Number(elapsed[1]) : null,
        params: item.history || item.detail || "",
        raw: item,
      },
    };
  }

  function buildModel(payload) {
    const data = payload || {};
    const projectMap = {};
    (data.projects || []).forEach((project) => {
      if (project && project.id) projectMap[project.id] = project.name || project.root_path || project.id;
    });
    const transfers = Array.isArray(data.transfers) ? data.transfers : [];
    const activity = Array.isArray(data.activity) ? data.activity : [];
    const logPath = data.activityLogPath || "";
    const records = [];
    const logs = [];
    transfers.forEach((item) => records.push(normalizeTransfer(item, projectMap, logPath)));
    activity.forEach((item) => {
      const record = normalizeActivity(item, logPath);
      if (record.flow === "legacy") records.push(record);
      else logs.push(record);
    });
    const sortDesc = (a, b) => {
      const ta = parseTime(a.time);
      const tb = parseTime(b.time);
      const va = ta ? ta.getTime() : 0;
      const vb = tb ? tb.getTime() : 0;
      if (vb !== va) return vb - va;
      return String(b.id).localeCompare(String(a.id));
    };
    records.sort(sortDesc);
    logs.sort(sortDesc);
    return {
      records: records,
      logs: logs,
      transfers: transfers,
      activity: activity,
      activityLogPath: logPath,
      errors: data.errors || {},
      loaded: { transfers: data.loadedTransfers !== false, activity: data.loadedActivity !== false },
    };
  }

  async function fetchAll(apiFn, existing) {
    const errors = {};
    let transfers = existing && existing.transfers;
    let activity = existing && existing.activity;
    let activityLogPath = (existing && existing.activityLogPath) || "";
    let projects = (existing && existing.projects) || [];
    let loadedTransfers = existing ? existing.loadedTransfers !== false : true;
    let loadedActivity = existing ? existing.loadedActivity !== false : true;
    const needTransfers = !existing || existing.reloadTransfers;
    const needActivity = !existing || existing.reloadActivity;
    const jobs = [];
    if (needTransfers) {
      jobs.push(apiFn("unified/transfers", { limit: 100 }).then((res) => {
        transfers = (res && res.items) || [];
        loadedTransfers = true;
      }).catch((err) => {
        errors.transfers = err && err.message ? err.message : "加载失败";
        loadedTransfers = false;
      }));
    }
    if (needActivity) {
      jobs.push(apiFn("unified/activity", { limit: 60 }).then((res) => {
        activity = (res && res.items) || [];
        activityLogPath = (res && res.log_path) || "";
        loadedActivity = true;
      }).catch((err) => {
        errors.activity = err && err.message ? err.message : "加载失败";
        loadedActivity = false;
      }));
    }
    if (!existing || !existing.projectsLoaded) {
      jobs.push(apiFn("unified/projects", {}).then((res) => {
        projects = (res && res.items) || [];
      }).catch(() => { projects = projects || []; }));
    }
    await Promise.all(jobs);
    const next = {
      transfers: transfers || [],
      activity: activity || [],
      activityLogPath: activityLogPath,
      projects: projects || [],
      errors: errors,
      loadedTransfers: loadedTransfers,
      loadedActivity: loadedActivity,
      projectsLoaded: true,
    };
    return Object.assign({}, next, {
      reloadTransfers: false,
      reloadActivity: false,
    });
  }

  function directionText(record) {
    if (["export_sessions", "import_sessions", "portable_package", "portable_restore"].includes(record.kindRaw)) {
      return record.directionLabel || record.kindLabel;
    }
    const source = record.sourceTool || "";
    const target = record.targetTool || "";
    if (source && target) return source + " → " + target;
    if (record.kindRaw === "passport/detach-start" || record.directionLabel === "交出") {
      return "交出" + (source ? " · " + source : "");
    }
    if (record.kindRaw === "passport/attach" || record.directionLabel === "接手") {
      return "接手" + (target ? " · " + target : (source ? " · " + source : ""));
    }
    if (source || target) return (source || "来源未记录") + " → " + (target || "目标未记录");
    return record.directionLabel || "其他";
  }

  function directionSubText(record) {
    if (record.sessionTitle) return record.sessionTitle;
    if (record.kindRaw === "switch_tool") {
      return (record.sourceTool || record.targetTool) ? (record.directionLabel || "") : "";
    }
    if (["export_sessions", "portable_package"].includes(record.kindRaw) && record.sourceTool) {
      return "来源：" + record.sourceTool;
    }
    if (record.targetTool) return "目标：" + record.targetTool;
    return "";
  }

  function matchesQuery(record, query) {
    if (!query) return true;
    const q = query.toLowerCase();
    const fields = [
      record.project, record.projectNote, record.sessionTitle, record.path,
      record.kindLabel, record.directionLabel, record.sourceTool, record.targetTool,
    ].concat((record.pathValues || []), Object.values(record.paths || {}));
    return fields.some((value) => String(value || "").toLowerCase().includes(q));
  }

  function filterRecords(model, filters) {
    const list = (model && model.records) || [];
    return list.filter((record) => {
      if (filters.category === "failed") {
        if (!["failed", "cancelled"].includes(record.status.key)) return false;
      } else if (filters.category !== "all") {
        if (record.category !== filters.category) return false;
      }
      if (filters.flow && record.flow !== filters.flow) return false;
      if (filters.query && !matchesQuery(record, filters.query)) return false;
      return true;
    });
  }

  function renderRecordRow(record) {
    const status = record.status;
    const project = record.project || record.projectNote || "项目未记录";
    const dir = directionText(record);
    const sub = directionSubText(record);
    const pathFlag = record.path && record.pathOpenable !== false && status.key === "completed" && record.kindRaw !== "portable_upload"
      ? '<span class="hv-path-flag">' + (record.kindRaw === "import_sessions" ? "可打开文件" : "可打开输出") + "</span>"
      : "";
    return '<button type="button" class="history-item hv-row" data-hv-record="' + esc(record.id) + '">' +
      '<span class="hv-cell hv-project"><b>' + esc(project) + "</b>" +
      (record.summary ? '<small class="hv-summary">' + esc(record.summary) + "</small>" : "") + pathFlag + "</span>" +
      '<span class="hv-cell hv-direction"><b>' + esc(dir) + "</b>" +
      (sub ? "<small>" + esc(sub) + "</small>" : "") + "</span>" +
      '<span class="hv-cell hv-status"><span class="pill ' + status.tone + '">' + esc(status.label) + "</span></span>" +
      '<span class="hv-cell hv-time" title="' + esc(fmtFullTime(record.time)) + '">' + esc(fmtRecentTime(record.time)) + "</span>" +
      "</button>";
  }

  function renderTechnicalHtml(record) {
    const tech = record.technical || {};
    const rows = [];
    const add = (label, value) => {
      if (value == null || value === "") return;
      rows.push('<div class="hv-kv"><span>' + esc(label) + "</span><b>" + esc(value) + "</b></div>");
    };
    add("任务类型", tech.taskType || record.kind);
    add("内部任务 ID", tech.taskId);
    add("任务编号", tech.jobId);
    add("数据库日志路径", tech.logPath || (record.flow === "legacy" ? "" : ""));
    add("SHA-256", tech.sha256);
    add("原始错误代码", tech.errorCode);
    const params = tech.params;
    const paramsText = typeof params === "string" ? params : JSON.stringify(params || {}, null, 2);
    const errorObjectText = tech.errorObject ? JSON.stringify(tech.errorObject, null, 2) : "";
    const rawText = JSON.stringify(tech.raw || record, null, 2);
    return '<details class="hv-tech" id="hv-tech-details">' +
      "<summary>技术详情</summary>" +
      '<div class="hv-kv-grid">' + rows.join("") + "</div>" +
      (paramsText && paramsText !== "{}" ? '<div class="hv-pre-label">运行参数</div><pre class="hv-pre">' + esc(paramsText) + "</pre>" : "") +
      (errorObjectText ? '<div class="hv-pre-label">完整错误对象</div><pre class="hv-pre">' + esc(errorObjectText) + "</pre>" : "") +
      (record.flow === "legacy" ? '<div class="hv-pre-label">原有工作台活动日志</div>' : '<div class="hv-pre-label">原始记录</div>') +
      '<pre class="hv-pre">' + esc(rawText) + "</pre>" +
      "</details>";
  }

  function renderDetailHtml(record) {
    const status = record.status;
    const toolsSource = record.sourceTool || "未记录";
    const toolsTarget = record.targetTool || "未记录";
    const rows = [];
    const add = (label, value) => {
      rows.push('<div class="hv-kv"><span>' + esc(label) + "</span><b>" + esc(value == null || value === "" ? "未记录" : value) + "</b></div>");
    };
    add("项目名称", record.project || record.projectNote || "项目未记录");
    if (record.sessionTitle) add("会话标题", record.sessionTitle);
    add("交接时间", fmtFullTime(record.time));
    add("来源工具", toolsSource);
    add("目标工具", toolsTarget);
    add("交接方向", record.directionLabel || "其他");
    add("交接状态", status.label);
    if (record.sessionCount != null) add("会话数量", fmtNum(record.sessionCount));
    if (record.messageCount != null) add("对话消息数", fmtNum(record.messageCount));
    if (record.toolRecordCount != null) add("工具记录数", fmtNum(record.toolRecordCount));
    const paths = record.paths && typeof record.paths === "object" ? record.paths : {};
    const pathRows = [
      ["来源项目", paths.source_project],
      ["接收方项目", paths.target_project],
      ["交接包位置", paths.passport],
      ["实际工作区", paths.workspace],
      ["材料目录", paths.materials],
      ["报告路径", paths.report],
    ];
    let addedPaths = false;
    pathRows.forEach(([label, value]) => {
      if (value) { add(label, value); addedPaths = true; }
    });
    if (!addedPaths) add(record.pathLabel || "输出位置", record.path || "未记录");
    if (record.failureReason) add("失败原因", record.failureReason);
    add("来源流程", record.flowLabel);
    const actions = [];
    const canOpen = record.path && record.pathOpenable !== false && status.key === "completed";
    if (canOpen) {
      actions.push('<button class="btn ghost small" type="button" data-hv-open="' + esc(record.path) + '">' + esc(record.openLabel || "打开所在文件夹") + "</button>");
    }
    if (record.path) {
      actions.push('<button class="btn ghost small" type="button" data-hv-copy="' + esc(record.path) + '">复制路径</button>');
    }
    if (record.canFillImport) {
      actions.push('<button class="btn ghost small" type="button" data-hv-fill="' + esc(record.path) + '">填入导入页</button>');
    }
    return '<div class="hv-detail">' +
      '<div class="hv-detail-title"><b>' + esc(record.project || record.projectNote || record.kindLabel || "交接记录") + "</b>" +
      '<span class="pill ' + status.tone + '">' + esc(status.label) + "</span></div>" +
      '<div class="hv-kv-grid">' + rows.join("") + "</div>" +
      (record.summary ? '<div class="hv-detail-summary">' + esc(record.summary) + "</div>" : "") +
      (actions.length ? '<div class="hv-detail-actions">' + actions.join("") + "</div>" : "") +
      renderTechnicalHtml(record) +
      "</div>";
  }

  function create(options) {
    options = options || {};
    const root = options.root;
    if (!root) throw new Error("ATHistoryView.create 需要 root 元素");
    const apiFn = options.api || (async function (action, body, method) {
      const response = await fetch("/api/" + action, {
        method: method || "POST",
        headers: { "Content-Type": "application/json", "X-AT-Token": TOKEN },
        body: method === "GET" ? undefined : JSON.stringify(body || {}),
        cache: "no-store",
      });
      let payload = null;
      try { payload = await response.json(); } catch (_) {
        throw new Error("本地后端返回了非 JSON 响应（HTTP " + response.status + "）");
      }
      if (!response.ok || !payload.ok) {
        const info = payload.error || {};
        const err = new Error(info.message || ("HTTP " + response.status));
        err.code = info.code || "error";
        throw err;
      }
      return payload.data;
    });
    const toast = options.onToast || function () {};

    root.innerHTML =
      '<div class="hv-page">' +
      '<div class="hv-head"><div><div class="eyebrow">交接记录</div>' +
      "<h1>以前交接过什么</h1>" +
      '<p class="hint">这里只显示本机真实记录：项目、方向、状态和保存位置。技术信息收在详情里。</p></div>' +
      '<div class="hv-head-actions">' +
      (options.onBack ? '<button class="btn ghost" id="hv-back" type="button">← 返回工作台</button>' : "") +
      '<button class="btn ghost" id="btn-refresh-history" type="button">刷新记录</button>' +
      "</div></div>" +
      '<div class="hv-toolbar">' +
      '<div class="hv-tabs" role="tablist" aria-label="按交接结果筛选">' +
      '<button type="button" class="hv-tab on" data-hv-cat="all">全部</button>' +
      '<button type="button" class="hv-tab" data-hv-cat="give">交出</button>' +
      '<button type="button" class="hv-tab" data-hv-cat="receive">接手</button>' +
      '<button type="button" class="hv-tab" data-hv-cat="failed">失败</button>' +
      "</div>" +
      '<select id="hv-flow-filter" aria-label="按来源流程筛选">' +
      '<option value="">全部来源流程</option>' +
      '<option value="unified">统一工作台</option>' +
      '<option value="legacy">原有交接工作台</option>' +
      "</select>" +
      '<input id="hv-search" type="search" placeholder="搜索已加载记录的项目名或路径" autocomplete="off" spellcheck="false" aria-label="搜索已加载记录">' +
      "</div>" +
      '<div class="hv-scope-hint" id="hv-scope-hint">搜索只筛选已加载记录（最近 100 条统一记录、60 条原有工作台活动）。</div>' +
      '<div id="hv-errors"></div>' +
      '<div class="card hv-list-card">' +
      '<div class="hv-list-head"><span>项目</span><span>方向</span><span>状态</span><span>时间</span></div>' +
      '<div id="history-transfers" class="hv-list"><div class="empty">正在加载交接记录…</div></div>' +
      "</div>" +
      '<details class="card hv-oplog" id="hv-oplog" hidden>' +
      '<summary>操作日志 <span id="hv-oplog-count"></span></summary>' +
      '<div id="hv-oplog-list" class="hv-oplog-list"></div>' +
      "</details>" +
      "</div>";

    const drawer = document.createElement("div");
    drawer.className = "hv-backdrop";
    drawer.id = "hv-drawer-backdrop";
    drawer.hidden = true;
    drawer.innerHTML =
      '<aside class="hv-drawer" role="dialog" aria-modal="true" aria-labelledby="hv-drawer-title">' +
      '<header class="hv-drawer-head"><div><div class="eyebrow">交接记录详情</div>' +
      '<h2 id="hv-drawer-title">记录详情</h2></div>' +
      '<button class="icon-btn" id="hv-drawer-close-x" type="button" aria-label="关闭">×</button></header>' +
      '<div class="hv-drawer-body" id="hv-drawer-body"></div>' +
      '<footer class="hv-drawer-foot"><span class="hint">关闭详情后会保留搜索条件、筛选与列表位置。</span>' +
      '<div class="hv-drawer-foot-actions">' +
      (options.onBack ? '<button class="btn ghost" id="hv-drawer-back" type="button">返回工作台</button>' : "") +
      '<button class="btn ghost" id="hv-drawer-close" type="button">关闭</button></div></footer>' +
      "</aside>";
    document.body.appendChild(drawer);

    const state = {
      model: buildModel({}),
      filters: { category: "all", flow: "", query: "" },
      loading: true,
      loadedOnce: false,
      activeRecordId: "",
      lastFocused: null,
      scrollEl: options.scrollEl || null,
      pending: null,
    };

    function findRecord(id) {
      const records = state.model.records || [];
      for (const item of records) if (item.id === id) return item;
      const logs = state.model.logs || [];
      for (const item of logs) if (item.id === id) return item;
      return null;
    }

    function renderErrors() {
      const box = document.getElementById("hv-errors");
      if (!box) return;
      const errors = state.model.errors || {};
      const parts = [];
      if (errors.transfers) {
        parts.push('<div class="warn-line hv-error">统一工作台记录加载失败：' + esc(errors.transfers) +
          ' <button class="btn ghost small" type="button" data-hv-retry="transfers">重试</button></div>');
      }
      if (errors.activity) {
        parts.push('<div class="warn-line hv-error">原有交接工作台活动加载失败：' + esc(errors.activity) +
          ' <button class="btn ghost small" type="button" data-hv-retry="activity">重试</button></div>');
      }
      box.innerHTML = parts.join("");
    }

    function renderLogs() {
      const details = document.getElementById("hv-oplog");
      const list = document.getElementById("hv-oplog-list");
      if (!details || !list) return;
      const logs = state.model.logs || [];
      if (!logs.length) {
        details.hidden = true;
        list.innerHTML = "";
        return;
      }
      details.hidden = false;
      document.getElementById("hv-oplog-count").textContent = logs.length + " 条";
      const logPath = state.model.activityLogPath;
      list.innerHTML = (logPath ? '<div class="hint hv-log-path">日志位置：<code class="mono">' + esc(logPath) + "</code></div>" : "") +
        logs.map((log) => '<div class="hv-log-row">' +
          '<span class="hv-time">' + esc(fmtFullTime(log.time)) + "</span>" +
          '<span class="pill ' + log.status.tone + '">' + esc(log.status.label) + "</span>" +
          "<b>" + esc(log.kindLabel) + "</b>" +
          '<span class="hv-log-detail">' + esc(log.summary || log.directionLabel || "") + "</span>" +
          (log.path ? '<button class="btn ghost small" type="button" data-hv-copy="' + esc(log.path) + '">复制路径</button>' : "") +
          "</div>").join("");
    }

    function render() {
      renderErrors();
      const list = document.getElementById("history-transfers");
      if (!list) return;
      if (state.loading && !state.loadedOnce) {
        list.innerHTML = '<div class="empty">正在加载交接记录…</div>';
        renderLogs();
        return;
      }
      const all = state.model.records || [];
      const errors = state.model.errors || {};
      const bothFailed = errors.transfers && errors.activity;
      if (bothFailed && !all.length) {
        list.innerHTML = '<div class="empty">交接记录加载失败。请检查本地后端后重试。</div>';
        renderLogs();
        return;
      }
      if (!all.length) {
        list.innerHTML = '<div class="empty hv-empty">还没有交接记录。完成一次交出或接手后，记录会显示在这里。</div>';
        renderLogs();
        return;
      }
      const rows = filterRecords(state.model, state.filters);
      if (!rows.length) {
        list.innerHTML = '<div class="empty hv-empty">没有符合条件的记录。</div>';
        renderLogs();
        return;
      }
      list.innerHTML = rows.map(renderRecordRow).join("");
      renderLogs();
    }

    function syncControls() {
      root.querySelectorAll("[data-hv-cat]").forEach((button) => {
        button.classList.toggle("on", button.dataset.hvCat === state.filters.category);
      });
      const flow = document.getElementById("hv-flow-filter");
      if (flow) flow.value = state.filters.flow;
      const search = document.getElementById("hv-search");
      if (search && search.value !== state.filters.query) search.value = state.filters.query;
    }

    function openDrawer(record, trigger) {
      if (!record) return;
      state.activeRecordId = record.id;
      state.lastFocused = trigger || document.activeElement;
      const title = document.getElementById("hv-drawer-title");
      if (title) title.textContent = record.project || record.kindLabel || "记录详情";
      const body = document.getElementById("hv-drawer-body");
      if (body) body.innerHTML = renderDetailHtml(record);
      drawer.hidden = false;
      const close = document.getElementById("hv-drawer-close-x");
      if (close) close.focus();
    }

    function closeDrawer() {
      if (drawer.hidden) return;
      drawer.hidden = true;
      const screen = root.querySelector('[data-hv-record="' + (state.activeRecordId || "").replace(/"/g, '\\"') + '"]');
      const target = screen || state.lastFocused;
      if (target && typeof target.focus === "function") target.focus();
      state.activeRecordId = "";
    }

    async function openFolder(path) {
      try {
        await apiFn("unified/open-folder", { path });
        toast("已打开目录");
      } catch (err) {
        if (err && err.code === "missing_folder") {
          toast("原位置已找不到该文件夹", true);
          return;
        }
        toast("打开目录失败：" + (err && err.message ? err.message : "未知错误"), true);
      }
    }

    async function copyValue(text) {
      const value = String(text == null ? "" : text);
      if (!value) { toast("没有可复制的内容", true); return; }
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
      toast("路径已复制");
    }

    root.addEventListener("click", (event) => {
      const target = event.target.closest ? event.target.closest("button, [data-hv-record]") : null;
      if (!target) return;
      if (target.id === "btn-refresh-history") {
        event.preventDefault();
        load();
        return;
      }
      if (target.id === "hv-back") {
        event.preventDefault();
        if (options.onBack) options.onBack();
        return;
      }
      if (target.dataset.hvCat) {
        state.filters.category = target.dataset.hvCat;
        syncControls();
        render();
        return;
      }
      if (target.dataset.hvRetry) {
        const kind = target.dataset.hvRetry;
        retrySource(kind);
        return;
      }
      if (target.dataset.hvRecord) {
        const record = findRecord(target.dataset.hvRecord);
        if (record) openDrawer(record, target);
      }
    });

    root.addEventListener("change", (event) => {
      if (event.target && event.target.id === "hv-flow-filter") {
        state.filters.flow = event.target.value || "";
        render();
      }
    });

    root.addEventListener("input", (event) => {
      if (event.target && event.target.id === "hv-search") {
        state.filters.query = event.target.value.trim();
        render();
      }
    });

    drawer.addEventListener("click", (event) => {
      if (event.target === drawer) {
        closeDrawer();
        return;
      }
      const target = event.target.closest ? event.target.closest("button") : null;
      if (!target) return;
      if (target.id === "hv-drawer-close" || target.id === "hv-drawer-close-x") {
        closeDrawer();
        return;
      }
      if (target.id === "hv-drawer-back") {
        closeDrawer();
        if (options.onBack) options.onBack();
        return;
      }
      if (target.dataset.hvOpen) {
        openFolder(target.dataset.hvOpen);
        return;
      }
      if (target.dataset.hvCopy) {
        copyValue(target.dataset.hvCopy);
        return;
      }
      if (target.dataset.hvFill) {
        closeDrawer();
        if (options.onFillImport) options.onFillImport(target.dataset.hvFill);
      }
    });

    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && !drawer.hidden) closeDrawer();
    });

    async function fetchWithRetry(kind) {
      const previous = state.model;
      const existing = {
        transfers: previous.transfers,
        activity: previous.activity,
        projects: (state.model && state.model.projects) || [],
        activityLogPath: previous.activityLogPath,
        loadedTransfers: previous.loadedTransfers,
        loadedActivity: previous.loadedActivity,
        reloadTransfers: kind === "transfers" || kind === "all",
        reloadActivity: kind === "activity" || kind === "all",
        projectsLoaded: state.projectsLoaded === true,
      };
      const next = await fetchAll(apiFn, existing);
      const model = buildModel(next);
      model.projects = next.projects;
      model.activityLogPath = next.activityLogPath;
      model.loaded = { transfers: next.loadedTransfers, activity: next.loadedActivity };
      return model;
    }

    function retrySource(kind) {
      state.loading = true;
      render();
      fetchWithRetry(kind).then((model) => {
        state.model = model;
        state.loading = false;
        state.loadedOnce = true;
        render();
      }).catch((err) => {
        state.loading = false;
        state.model.errors = state.model.errors || {};
        state.model.errors[kind] = err && err.message ? err.message : "加载失败";
        render();
      });
    }

    async function load() {
      const keepScroll = getScrollTop();
      state.loading = true;
      render();
      try {
        const next = await fetchWithRetry("all");
        state.model = next;
        state.loadedOnce = true;
        state.projectsLoaded = true;
      } catch (err) {
        state.model.errors = state.model.errors || {};
        if (state.model.loadedTransfers !== false) state.model.errors.transfers = err && err.message ? err.message : "加载失败";
        if (state.model.loadedActivity !== false) state.model.errors.activity = err && err.message ? err.message : "加载失败";
      } finally {
        state.loading = false;
        syncControls();
        render();
        restoreScrollTop(keepScroll);
      }
    }

    function getScrollTop() {
      const el = state.scrollEl || (root.closest && root.closest(".page-scroll, .main")) || null;
      return el ? el.scrollTop : null;
    }

    function restoreScrollTop(value) {
      if (value == null) return;
      const el = state.scrollEl || (root.closest && root.closest(".page-scroll, .main")) || null;
      if (el) el.scrollTop = value;
    }

    return {
      load: load,
      render: render,
      getState: function () { return { filters: Object.assign({}, state.filters), scrollTop: getScrollTop() }; },
      setState: function (next) {
        if (!next) return;
        if (next.filters) state.filters = Object.assign({ category: "all", flow: "", query: "" }, next.filters);
        syncControls();
        render();
        restoreScrollTop(next.scrollTop);
      },
      getScrollTop: getScrollTop,
      restoreScrollTop: restoreScrollTop,
      closeDrawer: closeDrawer,
      isLoaded: function () { return state.loadedOnce; },
      _state: state,
    };
  }

  function recentResultTags(record) {
    const tags = [];
    const dir = directionText(record);
    if (dir) tags.push({ text: dir, tone: "" });
    const detail = (record.technical && record.technical.params) || {};
    const summary = String(record.summary || "");
    let saved = detail.saved_percent != null ? detail.saved_percent
      : (detail.context_saved_percent != null ? detail.context_saved_percent
        : (detail.context_plan && detail.context_plan.saved_percent));
    if (saved == null) {
      const match = /省\s*(\d+(?:\.\d+)?)\s*%/.exec(summary);
      if (match) saved = match[1];
    }
    if (saved != null && Number(saved) > 0) {
      tags.push({ text: "省 " + Number(saved) + "%", tone: "ok" });
    }
    const ws = detail.workspace_mode || detail.restore_mode || detail.git_mode
      || (detail.context_plan && detail.context_plan.workspace_mode) || "";
    const evidence = [ws, summary, record.path, detail.workspace, detail.materials_dir]
      .filter(Boolean).join(" ");
    if (/worktree|work tree|隔离工作区/i.test(evidence) || /agentpassport-workspaces/i.test(evidence)) {
      tags.push({ text: "worktree", tone: "ok" });
    }
    return tags.slice(0, 3);
  }

  function renderRecent(container, model, options) {
    options = options || {};
    if (!container) return;
    const records = ((model && model.records) || []).slice(0, options.max || 3);
    if (!records.length) {
      container.innerHTML = '<div class="recent-empty" id="recent-empty">' +
        '<span class="hint">' + esc(options.emptyText || "还没有交接记录。完成一次交出或接手后，这里会显示真实记录。") + "</span></div>";
      return;
    }
    container.classList.add("hv-recent-list");
    container.innerHTML = records.map((record) => {
      const tags = recentResultTags(record).map((tag) =>
        '<span class="hv-result-tag' + (tag.tone ? " " + tag.tone : "") + '">' + esc(tag.text) + "</span>"
      ).join("");
      return '<button type="button" class="hv-recent-row" data-hv-recent="' + esc(record.id) + '" title="' + esc(record.sessionTitle || record.summary || "") + '">' +
        '<span class="hv-recent-project">' + esc(record.project || record.sessionTitle || record.projectNote || "项目未记录") + "</span>" +
        '<span class="hv-recent-result">' + tags + "</span>" +
        '<span class="hv-recent-status"><span class="pill ' + record.status.tone + '">' + esc(record.status.label) + "</span></span>" +
        '<span class="hv-recent-time" title="' + esc(fmtFullTime(record.time)) + '">' + esc(fmtRecentTime(record.time)) + "</span>" +
        "</button>";
    }).join("");
    if (options.onOpen) {
      container.querySelectorAll("[data-hv-recent]").forEach((button) => {
        button.addEventListener("click", () => options.onOpen(button.dataset.hvRecent));
      });
    }
  }

  window.ATHistoryView = {
    create: create,
    fetchAll: fetchAll,
    buildModel: buildModel,
    filterRecords: filterRecords,
    renderRecent: renderRecent,
    directionText: directionText,
    fmtFullTime: fmtFullTime,
    fmtRecentTime: fmtRecentTime,
    normalizeStatus: normalizeStatus,
  };
})();
