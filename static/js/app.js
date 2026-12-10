/*
 * STRM Sync Dashboard JavaScript Application (v2.0 高效率全库版)
 * 支持：全库10源一次跑 / 日常库(daily) / 月度库(monthly) / 多选批量跑 / 单库独立跑 /
 *       只读预览(Dry-Run) / 防误删熔断放行 / 温和通知 Emby / SSE 实时控制台 & 历史日志查看
 */

// ============================================
// 0. 全局异常捕获
// ============================================
window.onerror = function (message, source, lineno, colno, error) {
    const errorDiv = document.createElement("div");
    errorDiv.style.cssText =
        "position:fixed;top:10px;left:50%;transform:translateX(-50%);background:#ef4444;color:#fff;padding:14px 20px;border-radius:12px;box-shadow:0 10px 30px rgba(0,0,0,.35);z-index:99999;font-size:13px;max-width:90%;font-family:monospace;";
    errorDiv.innerHTML = `
        <div style="font-weight:bold;margin-bottom:6px;">⚠️ JavaScript 运行时异常：${message}</div>
        <div>位置: ${source}:${lineno}:${colno}</div>
        ${error && error.stack ? `<pre style="margin-top:6px;font-size:11px;white-space:pre-wrap;background:rgba(0,0,0,.2);padding:6px;border-radius:6px;max-height:160px;overflow-y:auto;">${error.stack}</pre>` : ""}
        <button onclick="this.parentElement.remove()" style="margin-top:10px;background:#fff;color:#ef4444;border:none;padding:4px 10px;border-radius:6px;cursor:pointer;font-weight:bold;font-size:11px;">关闭</button>
    `;
    document.body.appendChild(errorDiv);
    return false;
};

// ============================================
// 1. 初始化与全局状态
// ============================================
const token = localStorage.getItem("token");
if (!token) {
    window.location.href = "/login";
}

let currentActiveSection = "dashboard";
let statusInterval = null;
let eventSource = null;
let autoScroll = true;
let currentSourceFilter = "all";
let allSourcesCache = [];
let sourcesById = {};
let selectedSourceIds = new Set();
let viewingHistoryTaskId = null;

let gdRootPath = "/mnt";
let strmRootPath = "/mnt/strm";

const body = document.body;
const sidebarItems = document.querySelectorAll(".sidebar-menu li");
const themeToggleBtn = document.getElementById("themeToggleBtn");
const sidebarToggle = document.querySelector(".sidebar-toggle");
const logoutBtn = document.getElementById("logoutBtn");

const sections = {
    dashboard: document.getElementById("dashboardSection"),
    sources: document.getElementById("sourcesSection"),
    console: document.getElementById("consoleSection"),
    settings: document.getElementById("settingsSection"),
};

function escapeHtml(str) {
    return String(str ?? "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#39;");
}

async function apiFetch(url, options = {}) {
    options.headers = {
        ...options.headers,
        Authorization: `Bearer ${token}`,
    };
    try {
        const response = await fetch(url, options);
        if (response.status === 401) {
            localStorage.removeItem("token");
            window.location.href = "/login";
            return null;
        }
        return response;
    } catch (err) {
        console.error("API请求错误:", err);
        return null;
    }
}

async function loadSystemConfigPaths() {
    try {
        const res = await apiFetch("/api/system/config-paths");
        if (res && res.ok) {
            const data = await res.json();
            gdRootPath = data.gd_root || "/mnt";
            strmRootPath = data.strm_root || "/mnt/strm";
        }
    } catch (e) {
        console.error("加载安全路径配置异常:", e);
    }
}

function setTheme(theme) {
    if (body) body.setAttribute("data-theme", theme);
    localStorage.setItem("themeState", theme);
    if (themeToggleBtn) {
        themeToggleBtn.innerText = theme === "dark" ? "☀️ 切换浅色模式" : "🌗 切换黑暗模式";
    }
}

function switchSection(target) {
    if (currentActiveSection === target && target !== "console") return;

    sidebarItems.forEach((item) => {
        item.classList.toggle("active", item.getAttribute("data-target") === target);
    });

    Object.entries(sections).forEach(([k, sec]) => {
        if (sec) sec.style.display = k === target ? "block" : "none";
    });
    currentActiveSection = target;

    if (target === "dashboard") {
        loadDashboardData();
    } else if (target === "sources") {
        loadSources();
    } else if (target === "settings") {
        loadSettings();
    } else if (target === "console") {
        loadConsoleLogs();
    }
}

sidebarItems.forEach((item) => {
    item.addEventListener("click", () => {
        viewingHistoryTaskId = null;
        switchSection(item.getAttribute("data-target"));
    });
});

if (sidebarToggle) {
    sidebarToggle.addEventListener("click", () => {
        const isCollapsed = body.getAttribute("data-sidebar") === "collapsed";
        body.setAttribute("data-sidebar", isCollapsed ? "expanded" : "collapsed");
        localStorage.setItem("sidebarState", isCollapsed ? "expanded" : "collapsed");
    });
}

if (themeToggleBtn) {
    themeToggleBtn.addEventListener("click", () => {
        const cur = body.getAttribute("data-theme") || "light";
        setTheme(cur === "dark" ? "light" : "dark");
    });
}

if (logoutBtn) {
    logoutBtn.addEventListener("click", () => {
        localStorage.removeItem("token");
        localStorage.removeItem("username");
        window.location.href = "/login";
    });
}

// ============================================
// 2. 状态看板与任务控制中心
// ============================================
function getDashboardOptions() {
    return {
        force: document.getElementById("optForceRefresh")?.checked ?? true,
        dry_run: document.getElementById("optDryRun")?.checked ?? false,
        notify_emby: document.getElementById("optNotifyEmby")?.checked ?? false,
        force_delete: document.getElementById("optForceDelete")?.checked ?? false,
    };
}

function updateDryRunButtonLabels() {
    const isDry = document.getElementById("optDryRun")?.checked ?? false;
    const btnAll = document.getElementById("runAllSyncBtn");
    const btnDaily = document.getElementById("runDailySyncBtn");
    const btnMonthly = document.getElementById("runMonthlySyncBtn");
    const btnBackfill = document.getElementById("runEmbyBackfillBtn");
    if (btnAll) btnAll.innerText = isDry ? "🔍 预览全库差异" : "🌐 全库一次跑";
    if (btnDaily) btnDaily.innerText = isDry ? "🔍 预览日常库" : "📅 日常高频库";
    if (btnMonthly) btnMonthly.innerText = isDry ? "🔍 预览常规大库" : "📦 常规大库";
    if (btnBackfill) btnBackfill.innerText = isDry ? "🔍 预览近期补推" : "🔔 补推近期变更";
}

document.getElementById("optDryRun")?.addEventListener("change", updateDryRunButtonLabels);

async function triggerSyncPayload(payload, confirmMsg) {
    if (confirmMsg && !confirm(confirmMsg)) return;
    try {
        const res = await apiFetch("/api/tasks/run", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
        });
        if (res && res.ok) {
            viewingHistoryTaskId = null;
            if (consoleLogsBody) consoleLogsBody.innerHTML = "";
            switchSection("console");
            loadDashboardData();
        } else if (res) {
            const err = await res.json();
            alert(err.detail || "启动同步失败");
        }
    } catch (e) {
        alert("启动同步失败，发生网络错误");
    }
}

document.getElementById("runAllSyncBtn")?.addEventListener("click", () => {
    const opts = getDashboardOptions();
    const label = opts.dry_run ? "全库只读预览（不改文件）" : "全库全部启用源一次同步";
    triggerSyncPayload({ scope: "all", ...opts }, `确认启动【${label}】吗？`);
});

document.getElementById("runDailySyncBtn")?.addEventListener("click", () => {
    const opts = getDashboardOptions();
    triggerSyncPayload({ scope: "group", group: "daily", ...opts });
});

document.getElementById("runMonthlySyncBtn")?.addEventListener("click", () => {
    const opts = getDashboardOptions();
    const label = opts.dry_run ? "常规大库只读预览" : "常规大库（非日常启用源）同步";
    triggerSyncPayload({ scope: "group", group: "monthly", ...opts }, `确认启动【${label}】吗？`);
});

document.getElementById("runEmbyBackfillBtn")?.addEventListener("click", () => {
    const opts = getDashboardOptions();
    const bfScope = document.getElementById("backfillScope")?.value || "all";
    const bfHours = parseFloat(document.getElementById("backfillHours")?.value || "2");
    const payload = {
        scope: bfScope === "all" ? "all" : "group",
        group: bfScope === "all" ? "" : bfScope,
        force: false,
        dry_run: opts.dry_run,
        notify_emby: true,
        notify_recent_hours: bfHours,
    };
    const msg = opts.dry_run
        ? ""
        : `确认扫描本地最近 ${bfHours} 小时新增的 STRM，折叠后分波次补推给 Emby 刷新吗？（零云盘 API 消耗）`;
    triggerSyncPayload(payload, msg);
});

async function handleStopSync() {
    if (!confirm("确定要强行终止当前运行中的同步任务吗？")) return;
    const res = await apiFetch("/api/tasks/stop", { method: "POST" });
    if (res && res.ok) {
        loadDashboardData();
    }
}

document.getElementById("stopSyncBtn")?.addEventListener("click", handleStopSync);
document.getElementById("consoleStopBtn")?.addEventListener("click", handleStopSync);

async function loadDashboardData() {
    try {
        const [statusRes, sourcesRes, settingsRes] = await Promise.all([
            apiFetch("/api/tasks/status"),
            apiFetch("/api/sources"),
            apiFetch("/api/settings"),
        ]);

        if (sourcesRes && sourcesRes.ok) {
            const srcData = await sourcesRes.json();
            allSourcesCache = srcData;
            sourcesById = {};
            srcData.forEach((s) => (sourcesById[s.id] = s));
            const enabledCnt = srcData.filter((s) => s.enabled !== 0).length;
            const dailyCnt = srcData.filter((s) => s.sync_group === "daily").length;
            const moviesCnt = srcData.filter((s) => s.sync_group === "movies").length;
            const seriesCnt = srcData.filter((s) => s.sync_group === "series").length;
            const othersCnt = srcData.filter((s) => !["daily", "movies", "series"].includes(s.sync_group)).length;
            const elCnt = document.getElementById("statSourceCount");
            const elSub = document.getElementById("statSourceSub");
            if (elCnt) elCnt.innerText = `${enabledCnt} / ${srcData.length} 个`;
            if (elSub) elSub.innerText = `日常${dailyCnt} · 电影${moviesCnt} · 剧集${seriesCnt} · 其他${othersCnt}`;
        }

        const statusData = statusRes && statusRes.ok ? await statusRes.json() : null;

        if (settingsRes && settingsRes.ok) {
            const cfgData = await settingsRes.json();
            const sched = (statusData && statusData.schedule) || {};
            const elDaily = document.getElementById("dashDailyCronText");
            const elDailyNext = document.getElementById("dashDailyNextRun");
            const elMain = document.getElementById("dashMainCronText");
            const elMainScope = document.getElementById("dashMainScopeText");
            const elMainNext = document.getElementById("dashMainNextRun");
            const elStatus = document.getElementById("dashCronStatus");

            if (elDaily) elDaily.innerText = cfgData.daily_cron_expression || "已关闭";
            if (elDailyNext) elDailyNext.innerText = sched.daily_next_run || "-";
            if (elMain) elMain.innerText = cfgData.cron_expression || "已关闭";
            const scopeMap = { all: "全库", monthly: "常规大库", daily: "日常库" };
            if (elMainScope) elMainScope.innerText = scopeMap[cfgData.cron_target_scope] || "全库";
            if (elMainNext) elMainNext.innerText = sched.main_next_run || "-";

            if (elStatus) {
                const active = Boolean((cfgData.cron_expression && cfgData.cron_expression.trim()) || (cfgData.daily_cron_expression && cfgData.daily_cron_expression.trim()));
                elStatus.innerText = active ? (cfgData.cron_force_update ? "运行中 (强刷)" : "运行中") : "已暂停";
                elStatus.className = active ? "status-badge status-success" : "status-badge status-stopped";
            }
        }

        if (!statusData) return;

        const runBtns = [
            document.getElementById("runAllSyncBtn"),
            document.getElementById("runDailySyncBtn"),
            document.getElementById("runMonthlySyncBtn"),
            document.getElementById("runEmbyBackfillBtn"),
        ];
        const stopBtn = document.getElementById("stopSyncBtn");
        const consoleStopBtn = document.getElementById("consoleStopBtn");
        const statusTip = document.getElementById("syncStatusTip");

        if (statusData.running) {
            runBtns.forEach((b) => b && (b.disabled = true));
            if (stopBtn) stopBtn.style.display = "inline-flex";
            if (consoleStopBtn) consoleStopBtn.style.display = "inline-flex";
            if (statusTip) {
                const meta = statusData.current_task_meta || {};
                const dryTag = meta.dry_run ? " [只读预览]" : "";
                statusTip.innerText = `⚡ 正在执行任务 #${statusData.current_task_id}：${meta.target_label || "同步中"}${dryTag}...`;
                statusTip.style.color = "var(--primary)";
                statusTip.style.display = "block";
            }
            if (!viewingHistoryTaskId) {
                connectLogStream(statusData.current_task_id, statusData.current_task_meta);
            }
        } else {
            runBtns.forEach((b) => b && (b.disabled = false));
            if (stopBtn) stopBtn.style.display = "none";
            if (consoleStopBtn) consoleStopBtn.style.display = "none";
            if (statusTip) statusTip.style.display = "none";

            const latest = statusData.history && statusData.history.length > 0 ? statusData.history[0] : null;
            const elParsed = document.getElementById("statParsed");
            const elWritten = document.getElementById("statWritten");
            const elMeta = document.getElementById("statMetadata");
            const elRemoved = document.getElementById("statRemoved");

            if (latest) {
                if (elParsed) elParsed.innerText = (latest.items_parsed || 0).toLocaleString();
                const upd = latest.strm_updated || 0;
                if (elWritten) elWritten.innerText = upd > 0 ? `${latest.strm_written || 0} (~${upd})` : `${latest.strm_written || 0}`;
                if (elMeta) elMeta.innerText = (latest.metadata_synced || 0).toLocaleString();
                const remTotal = (latest.files_removed || 0) + (latest.mediainfo_removed || 0) + (latest.dirs_removed || 0);
                if (elRemoved) elRemoved.innerText = remTotal.toLocaleString();
            }

            if (eventSource) {
                eventSource.close();
                eventSource = null;
                if (consoleStatusDot) consoleStatusDot.className = "console-dot inactive";
                if (consoleStatusText) consoleStatusText.innerText = "任务已结束";
            }
        }

        renderHistoryTable(statusData.history);
    } catch (e) {
        console.error("加载状态看板报错:", e);
    }
}

function renderHistoryTable(history) {
    const tbody = document.getElementById("taskHistoryBody");
    if (!tbody) return;

    if (!history || history.length === 0) {
        tbody.innerHTML = `<tr><td colspan="10" style="text-align: center; color: var(--text-muted);">暂无执行记录</td></tr>`;
        return;
    }

    tbody.innerHTML = history
        .map((t) => {
            let triggerText = t.trigger_type === "manual" ? "👤 手动" : "⏰ 定时";
            if (t.force_update) triggerText += " (强刷)";
            const scopeLabel = escapeHtml(t.target_label || "全库同步");
            const dryBadge = t.dry_run ? '<span class="status-badge badge-dry">预览</span>' : "";

            const statusClass = `status-${t.status}`;
            const statusZh =
                {
                    running: "运行中",
                    success: "成功",
                    warning: "熔断/警告",
                    failed: "失败",
                    stopped: "已终止",
                }[t.status] || t.status;

            const strmUpd = t.strm_updated || 0;
            const strmCell = `${t.strm_written || 0}${strmUpd > 0 ? ` (~${strmUpd})` : ""} (${t.metadata_synced || 0})`;
            const fRem = t.files_removed || 0;
            const miRem = t.mediainfo_removed || 0;
            const dRem = t.dirs_removed || 0;
            const remCell = `${fRem} (MI:${miRem} / Dir:${dRem})`;

            return `
            <tr>
                <td>#${t.id}</td>
                <td><span style="font-weight:600;">${scopeLabel}</span>${dryBadge}</td>
                <td>${triggerText}</td>
                <td><span class="status-badge ${statusClass}">${statusZh}</span></td>
                <td>${(t.items_parsed || 0).toLocaleString()}</td>
                <td>${strmCell}</td>
                <td>${remCell}</td>
                <td>${t.elapsed_time ? t.elapsed_time.toFixed(2) + "s" : "-"}</td>
                <td>${t.start_time || "-"}</td>
                <td style="white-space:nowrap;">
                    <button class="btn btn-secondary" style="padding: 4px 8px; font-size:11px; margin-right:4px;" onclick="viewTaskLog(${t.id})">👁️ 查看</button>
                    <button class="btn btn-secondary" style="padding: 4px 8px; font-size:11px;" onclick="downloadLog(${t.id})">📥 下载</button>
                </td>
            </tr>
        `;
        })
        .join("");
}

window.downloadLog = function (taskId) {
    window.open(`/api/tasks/logs/download/${taskId}?token=${token}`, "_blank");
};

window.viewTaskLog = async function (taskId) {
    viewingHistoryTaskId = taskId;
    switchSection("console");
    if (eventSource) {
        eventSource.close();
        eventSource = null;
    }
    if (consoleStatusDot) consoleStatusDot.className = "console-dot inactive";
    if (consoleStatusText) consoleStatusText.innerText = "历史任务回看";
    const badge = document.getElementById("consoleTaskBadge");
    if (badge) {
        badge.innerText = `Task #${taskId}`;
        badge.style.display = "inline-block";
    }
    if (consoleLogsBody) {
        consoleLogsBody.innerHTML = '<div class="log-line log-info">正在加载历史日志...</div>';
    }
    const res = await apiFetch(`/api/tasks/logs/text/${taskId}`);
    if (res && res.ok) {
        const data = await res.json();
        if (consoleLogsBody) {
            consoleLogsBody.innerHTML = "";
            if (data.logs && data.logs.length > 0) {
                data.logs.forEach((line) => appendLogLine(line));
            } else {
                consoleLogsBody.innerHTML = '<div class="log-line log-info">该任务暂无可用日志内容。</div>';
            }
        }
    }
};

// ============================================
// 3. 控制台实时日志流
// ============================================
const consoleLogsBody = document.getElementById("consoleLogsBody");
const consoleStatusDot = document.getElementById("consoleStatusDot");
const consoleStatusText = document.getElementById("consoleStatusText");

async function loadConsoleLogs() {
    if (viewingHistoryTaskId) return;
    try {
        const res = await apiFetch("/api/tasks/status");
        if (!res || !res.ok) return;
        const data = await res.json();

        if (data.running) {
            if (!eventSource) {
                if (consoleLogsBody) consoleLogsBody.innerHTML = "";
                connectLogStream(data.current_task_id, data.current_task_meta);
            }
        } else {
            if (eventSource) {
                eventSource.close();
                eventSource = null;
            }
            const latest = data.history && data.history.length > 0 ? data.history[0] : null;
            if (latest) {
                if (consoleStatusDot) consoleStatusDot.className = "console-dot inactive";
                if (consoleStatusText) consoleStatusText.innerText = "最近一次日志";
                const badge = document.getElementById("consoleTaskBadge");
                if (badge) {
                    badge.innerText = `Task #${latest.id} · ${latest.target_label || "全库同步"}`;
                    badge.style.display = "inline-block";
                }
                const logRes = await apiFetch(`/api/tasks/logs/text/${latest.id}`);
                if (logRes && logRes.ok) {
                    const logData = await logRes.json();
                    if (consoleLogsBody) {
                        consoleLogsBody.innerHTML = "";
                        (logData.logs || []).forEach((line) => appendLogLine(line));
                    }
                }
            }
        }
    } catch (e) {
        console.error("加载控制台日志异常:", e);
    }
}

function connectLogStream(taskId, meta) {
    if (eventSource) return;
    if (consoleStatusDot) consoleStatusDot.className = "console-dot";
    if (consoleStatusText) consoleStatusText.innerText = "实时传输中...";
    const badge = document.getElementById("consoleTaskBadge");
    if (badge && taskId) {
        badge.innerText = `Task #${taskId} · ${(meta && meta.target_label) || "运行中"}`;
        badge.style.display = "inline-block";
    }

    eventSource = new EventSource(`/api/tasks/logs/stream?token=${token}`);
    eventSource.onmessage = (event) => appendLogLine(event.data);
    eventSource.onerror = () => {
        if (consoleStatusDot) consoleStatusDot.className = "console-dot inactive";
        if (consoleStatusText) consoleStatusText.innerText = "等待重连...";
    };
}

function appendLogLine(text) {
    if (!consoleLogsBody) return;
    const lineDiv = document.createElement("div");
    lineDiv.className = "log-line";

    if (text.includes("ERROR") || text.includes("CIRCUIT_BREAKER")) {
        lineDiv.classList.add("log-error");
    } else if (text.includes("WARNING")) {
        lineDiv.classList.add("log-warning");
    } else if (text.includes("DONE") || text.includes("Finished") || text.includes("finished") || text.includes("[EMBY]")) {
        lineDiv.classList.add("log-success");
    } else if (text.includes("[RCLONE]") || text.includes("[DRY-RUN]")) {
        lineDiv.classList.add("log-info");
    } else if (text.includes("Summary") || text.includes("ALL SOURCES PROCESSED") || text.includes("[GROUP-FASTLIST]")) {
        lineDiv.classList.add("log-accent");
    }

    lineDiv.innerText = text;
    consoleLogsBody.appendChild(lineDiv);
    if (autoScroll) {
        consoleLogsBody.scrollTop = consoleLogsBody.scrollHeight;
    }
}

document.getElementById("clearConsoleBtn")?.addEventListener("click", () => {
    if (consoleLogsBody) consoleLogsBody.innerHTML = '<div class="log-line log-info">控制台已清屏。</div>';
});

document.getElementById("scrollToggleBtn")?.addEventListener("click", () => {
    autoScroll = !autoScroll;
    const btn = document.getElementById("scrollToggleBtn");
    if (btn) btn.innerText = autoScroll ? "⬇️ 自动滚动: 开启" : "⏸️ 自动滚动: 关闭";
});

// ============================================
// 4. 同步源管理（单库独立跑 / 多选 / 分组 / 10库一键补齐）
// ============================================
const sourceGridContainer = document.getElementById("sourceGridContainer");
const sourceModal = document.getElementById("sourceModal");
const sourceForm = document.getElementById("sourceForm");
const modalTitle = document.getElementById("modalTitle");

function updateBatchBar() {
    const bar = document.getElementById("batchSelectBar");
    const cnt = document.getElementById("batchSelectedCount");
    if (!bar || !cnt) return;
    if (selectedSourceIds.size > 0) {
        bar.style.display = "flex";
        cnt.innerText = String(selectedSourceIds.size);
    } else {
        bar.style.display = "none";
    }
}

window.toggleSelectSource = function (id, checked) {
    if (checked) selectedSourceIds.add(id);
    else selectedSourceIds.delete(id);
    const card = sourceGridContainer?.querySelector(`.source-card[data-id="${id}"]`);
    if (card) card.classList.toggle("source-selected", checked);
    updateBatchBar();
};

document.getElementById("batchClearBtn")?.addEventListener("click", () => {
    selectedSourceIds.clear();
    updateBatchBar();
    loadSources();
});

document.getElementById("batchDryRunBtn")?.addEventListener("click", () => {
    const ids = Array.from(selectedSourceIds);
    if (!ids.length) return;
    triggerSyncPayload({ scope: "selected", source_ids: ids, force: true, dry_run: true });
});

document.getElementById("batchRunSelectedBtn")?.addEventListener("click", () => {
    const ids = Array.from(selectedSourceIds);
    if (!ids.length) return;
    triggerSyncPayload(
        { scope: "selected", source_ids: ids, force: true, dry_run: false },
        `确认强刷同步已勾选的 ${ids.length} 个同步源吗？`
    );
});

document.getElementById("srcRunAllBtn")?.addEventListener("click", () => {
    triggerSyncPayload({ scope: "all", force: true, dry_run: false }, "确认对全部启用的同步源执行【全库一次跑（强刷云盘）】吗？");
});

document.getElementById("srcRunDailyBtn")?.addEventListener("click", () => {
    triggerSyncPayload({ scope: "group", group: "daily", force: true, dry_run: false });
});

document.getElementById("runCurrentCategoryBtn")?.addEventListener("click", () => {
    if (["daily", "movies", "series", "others"].includes(currentSourceFilter)) {
        const catNames = { daily: "日常高频", movies: "电影库", series: "剧集库", others: "其他库" };
        triggerSyncPayload(
            { scope: "group", group: currentSourceFilter, force: true, dry_run: false },
            `确认强刷同步【${catNames[currentSourceFilter]}】分类下的全部启用源吗？`
        );
    }
});

document.getElementById("exportSourcesBtn")?.addEventListener("click", async () => {
    const res = await apiFetch("/api/sources/export");
    if (!res || !res.ok) return alert("导出同步源配置失败");
    const data = await res.json();
    const blob = new Blob([JSON.stringify(data.sources || [], null, 2)], { type: "application/json;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `strm_sources_${new Date().toISOString().slice(0, 10)}.json`;
    a.click();
    URL.revokeObjectURL(url);
});

const importSourcesFile = document.getElementById("importSourcesFile");
document.getElementById("importSourcesBtn")?.addEventListener("click", () => {
    if (importSourcesFile) {
        importSourcesFile.value = "";
        importSourcesFile.click();
    }
});

importSourcesFile?.addEventListener("change", async (e) => {
    const file = e.target.files?.[0];
    if (!file) return;
    try {
        const text = await file.text();
        const parsed = JSON.parse(text);
        const list = Array.isArray(parsed) ? parsed : parsed.sources;
        if (!Array.isArray(list) || list.length === 0) {
            return alert("JSON 格式无效：需要包含同步源数组（[...] 或 {\"sources\": [...]}）。");
        }
        const overwrite = confirm(`检测到 ${list.length} 个同步源。\n点击【确定】覆盖同名已有源，点击【取消】仅增量新增缺失源。`);
        const res = await apiFetch("/api/sources/import", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ sources: list, overwrite }),
        });
        if (res && res.ok) {
            const data = await res.json();
            alert(data.message || "导入成功");
            loadSources();
            loadDashboardData();
        } else if (res) {
            const err = await res.json();
            alert(err.detail || "导入失败");
        }
    } catch (err) {
        alert("解析 JSON 文件失败: " + err.message);
    }
});

async function loadSources() {
    try {
        const res = await apiFetch("/api/sources");
        if (!res || !res.ok) return;
        const sources = await res.json();
        allSourcesCache = sources;
        sourcesById = {};
        sources.forEach((s) => (sourcesById[s.id] = s));

        // 更新左侧分类计数
        const dailyCount = sources.filter((s) => s.sync_group === "daily").length;
        const moviesCount = sources.filter((s) => s.sync_group === "movies").length;
        const seriesCount = sources.filter((s) => s.sync_group === "series").length;
        const othersCount = sources.filter((s) => !["daily", "movies", "series"].includes(s.sync_group)).length;
        const elAll = document.getElementById("cntAll");
        const elDaily = document.getElementById("cntDaily");
        const elMovies = document.getElementById("cntMovies");
        const elSeries = document.getElementById("cntSeries");
        const elOthers = document.getElementById("cntOthers");
        if (elAll) elAll.innerText = String(sources.length);
        if (elDaily) elDaily.innerText = String(dailyCount);
        if (elMovies) elMovies.innerText = String(moviesCount);
        if (elSeries) elSeries.innerText = String(seriesCount);
        if (elOthers) elOthers.innerText = String(othersCount);

        const curCatBtn = document.getElementById("runCurrentCategoryBtn");
        if (curCatBtn) {
            const catNames = { daily: "日常高频", movies: "电影库", series: "剧集库", others: "其他库" };
            if (catNames[currentSourceFilter]) {
                curCatBtn.style.display = "inline-flex";
                curCatBtn.innerText = `⚡ 同步${catNames[currentSourceFilter]}`;
            } else {
                curCatBtn.style.display = "none";
            }
        }

        if (!sourceGridContainer) return;

        let filtered = sources;
        if (currentSourceFilter === "daily") {
            filtered = sources.filter((s) => s.sync_group === "daily");
        } else if (currentSourceFilter === "movies") {
            filtered = sources.filter((s) => s.sync_group === "movies");
        } else if (currentSourceFilter === "series") {
            filtered = sources.filter((s) => s.sync_group === "series");
        } else if (currentSourceFilter === "others") {
            filtered = sources.filter((s) => !["daily", "movies", "series"].includes(s.sync_group));
        }

        if (filtered.length === 0) {
            sourceGridContainer.innerHTML = `
                <div class="card" style="grid-column: 1/-1; text-align: center; padding: 40px; color: var(--text-muted);">
                    <h3>当前分类下暂无同步源</h3>
                    <p style="font-size:13px; margin-top:10px;">可点击右上角「➕ 新增源」或「📥 导入」批量添加同步映射。</p>
                </div>
            `;
            return;
        }

        const canDrag = currentSourceFilter === "all";

        sourceGridContainer.innerHTML = filtered
            .map((s) => {
                const isEnabled = s.enabled !== 0;
                const isChecked = selectedSourceIds.has(s.id);
                const groupBadgeMap = {
                    daily: '<span class="status-badge badge-group-daily" style="font-size:10px;">📅 日常</span>',
                    movies: '<span class="status-badge badge-group-movies" style="font-size:10px;">🎬 电影库</span>',
                    series: '<span class="status-badge badge-group-series" style="font-size:10px;">📺 剧集库</span>',
                    others: '<span class="status-badge badge-group-others" style="font-size:10px;">🎵 其他</span>',
                };
                const groupBadge = groupBadgeMap[s.sync_group] || groupBadgeMap.others;
                const libBadge = s.library_label
                    ? `<span class="status-badge status-running" style="font-size:10px;">${escapeHtml(s.library_label)}</span>`
                    : "";
                const pinBadge =
                    s.is_pinned !== 0
                        ? '<span class="status-badge" style="font-size:10px;background:rgba(245,158,11,.15);color:#f59e0b;">📌 置顶</span>'
                        : "";
                const statusBadge = isEnabled
                    ? '<span class="status-badge status-success" style="font-size:10px;">启用</span>'
                    : '<span class="status-badge status-stopped" style="font-size:10px;">已停用</span>';
                const protCnt = Array.isArray(s.protected_subdirs) ? s.protected_subdirs.length : 0;
                const protBadge = protCnt > 0 ? `<span class="status-badge status-stopped" style="font-size:10px;" title="清理空目录时受保护的子目录数">🛡️ 保护 ${protCnt} 目录</span>` : "";

                const pinBtnStyle =
                    s.is_pinned !== 0 ? "background:rgba(245,158,11,.12);color:#f59e0b;" : "";

                return `
                <div class="card source-card ${isEnabled ? "" : "source-disabled"} ${isChecked ? "source-selected" : ""}" draggable="${canDrag}" data-id="${s.id}">
                    <div class="source-card-title" style="flex-wrap: wrap; gap: 6px;">
                        <div style="display:flex; align-items:center; gap:8px;">
                            <input type="checkbox" class="source-check" ${isChecked ? "checked" : ""} onchange="toggleSelectSource(${s.id}, this.checked)" title="勾选以批量同步">
                            <h3>${escapeHtml(s.name)}</h3>
                        </div>
                        <div style="display: flex; gap: 4px; flex-wrap: wrap;">
                            ${pinBadge}
                            ${groupBadge}
                            ${libBadge}
                            ${statusBadge}
                            ${protBadge}
                        </div>
                    </div>

                    <div class="source-path-item">
                        <strong>云盘挂载前缀 (GD)</strong>
                        <span>${escapeHtml(s.gd_path)}</span>
                    </div>
                    <div class="source-path-item">
                        <strong>本地 STRM 目录</strong>
                        <span>${escapeHtml(s.strm_path)}</span>
                    </div>
                    <div class="source-path-item">
                        <strong>rclone 远端路径</strong>
                        <span>${escapeHtml(s.remote_path)}</span>
                    </div>

                    <div class="source-card-actions" style="display: flex; gap: 5px; flex-wrap: nowrap; align-items: center;">
                        <button class="btn btn-secondary" style="padding: 6px 8px; font-size:12px;" onclick="runSingleSync(${s.id}, true, true)" title="只读预览该库差异，不改任何文件">🔍 预览</button>
                        <button class="btn btn-primary" style="padding: 6px 10px; font-size:12px; flex: 1;" onclick="runSingleSync(${s.id}, true, false)" title="直连云盘强刷同步该库">⚡ 强刷</button>
                        <button class="btn btn-secondary" style="padding: 6px 8px; font-size:12px;" onclick="runSingleSync(${s.id}, false, false)" title="使用本地缓存快速跑一次">🚀 缓存</button>
                        <button class="btn btn-secondary" style="padding: 6px 7px; font-size:12px; ${pinBtnStyle}" onclick="pinSource(${s.id})" title="${s.is_pinned ? "取消置顶" : "置顶"}">${s.is_pinned ? "📍" : "📌"}</button>
                        <button class="btn btn-secondary" style="padding: 6px 7px; font-size:12px;" onclick="toggleEnableSource(${s.id})" title="${isEnabled ? "停用(跳过全库同步)" : "启用(参与全库同步)"}">${isEnabled ? "⏸️" : "▶️"}</button>
                        <button class="btn btn-secondary" style="padding: 6px 7px; font-size:12px;" onclick="openEditModalById(${s.id})" title="编辑">✏️</button>
                        <button class="btn btn-danger" style="padding: 6px 7px; font-size:12px;" onclick="deleteSource(${s.id})" title="删除">🗑️</button>
                    </div>
                </div>
            `;
            })
            .join("");

        if (canDrag) {
            bindDragEvents();
        }
        updateBatchBar();
    } catch (e) {
        console.error("加载同步源列表失败:", e);
    }
}

window.runSingleSync = function (sourceId, force, dryRun) {
    const s = sourcesById[sourceId];
    const title = s ? s.library_label || s.name : `#${sourceId}`;
    const mode = dryRun ? "只读预览" : force ? "强刷同步" : "缓存同步";
    const opts = getDashboardOptions();
    triggerSyncPayload(
        {
            scope: "single",
            source_id: sourceId,
            force: force,
            dry_run: dryRun,
            force_delete: opts.force_delete,
            notify_emby: opts.notify_emby,
        },
        dryRun ? "" : `确定对【${title}】执行【${mode}】吗？`
    );
};

window.pinSource = async function (sourceId) {
    const res = await apiFetch(`/api/sources/${sourceId}/pin`, { method: "POST" });
    if (res && res.ok) {
        loadSources();
        loadDashboardData();
    }
};

window.toggleEnableSource = async function (sourceId) {
    const res = await apiFetch(`/api/sources/${sourceId}/toggle-enable`, { method: "POST" });
    if (res && res.ok) {
        loadSources();
        loadDashboardData();
    }
};

window.deleteSource = async function (id) {
    const s = sourcesById[id];
    const name = s ? s.name : `#${id}`;
    if (!confirm(`确定要删除同步源 [${name}] 吗？\n该操作仅删除面板配置，不会删除本地已生成的 strm 文件。`)) return;
    const res = await apiFetch(`/api/sources/${id}`, { method: "DELETE" });
    if (res && res.ok) {
        selectedSourceIds.delete(id);
        loadSources();
        loadDashboardData();
    }
};

// ============================================
// 5. 本地目录级联选择器与弹窗
// ============================================
class CascadingSelector {
    constructor(containerId, rootPath, onPathChange) {
        this.container = document.getElementById(containerId);
        this.rootPath = rootPath;
        this.onPathChange = onPathChange;
        this.selects = [];
    }
    async init(initialPath = "") {
        if (!this.container) return;
        this.container.innerHTML = "";
        this.selects = [];
        if (initialPath) {
            await this.loadPathRecursive(initialPath);
        } else {
            await this.loadLevel(this.rootPath);
        }
    }
    async loadLevel(parentPath) {
        if (!this.container) return null;
        const subdirs = await getSubdirs(parentPath);
        if (subdirs.length === 0) return null;
        const select = document.createElement("select");
        select.className = "form-control";
        select.style.cssText = "font-size:12px;flex:1;min-width:120px;padding:6px 10px;cursor:pointer;margin-top:4px;";
        select.innerHTML = `<option value="">-- 选择 ${this.selects.length + 1} 级目录 --</option>`;
        subdirs.forEach((item) => {
            const opt = document.createElement("option");
            opt.value = item;
            opt.innerText = item;
            select.appendChild(opt);
        });
        this.container.appendChild(select);
        this.selects.push(select);
        select.addEventListener("change", async () => {
            const idx = this.selects.indexOf(select);
            while (this.selects.length > idx + 1) {
                this.selects.pop()?.remove();
            }
            const cur = this.getCurrentPath();
            this.onPathChange(cur);
            if (select.value) await this.loadLevel(cur);
        });
        return select;
    }
    getCurrentPath() {
        const parts = this.selects.map((s) => s.value).filter((v) => v !== "");
        return parts.length === 0 ? this.rootPath : this.rootPath + "/" + parts.join("/");
    }
    async loadPathRecursive(targetPath) {
        if (!targetPath || typeof targetPath !== "string") {
            await this.loadLevel(this.rootPath);
            return;
        }
        let relative = targetPath.startsWith(this.rootPath) ? targetPath.substring(this.rootPath.length) : "";
        relative = relative.replace(/^\/+/, "");
        const parts = relative ? relative.split("/") : [];
        let curParent = this.rootPath;
        for (let i = 0; i <= parts.length; i++) {
            const select = await this.loadLevel(curParent);
            if (!select) break;
            const targetVal = parts[i];
            if (targetVal) {
                select.value = targetVal;
                curParent = curParent + "/" + targetVal;
            } else {
                break;
            }
        }
    }
}

async function getSubdirs(parentPath) {
    try {
        const res = await apiFetch(`/api/system/dirs?parent_path=${encodeURIComponent(parentPath)}`);
        return res && res.ok ? await res.json() : [];
    } catch {
        return [];
    }
}

const sourceGdInput = document.getElementById("sourceGd");
const sourceStrmInput = document.getElementById("sourceStrm");
const testRcloneBtn = document.getElementById("testRcloneBtn");
const testRcloneResult = document.getElementById("testRcloneResult");

const gdSelector = new CascadingSelector("gdSelectContainer", gdRootPath, (path) => {
    if (sourceGdInput) {
        sourceGdInput.value = path;
        handleGdPathChange(path);
    }
});

const strmSelector = new CascadingSelector("strmSelectContainer", strmRootPath, (path) => {
    if (sourceStrmInput) sourceStrmInput.value = path;
});

function handleGdPathChange(gdPath) {
    gdPath = gdPath.trim();
    if (!gdPath) return;
    let relative = gdPath.startsWith(gdRootPath) ? gdPath.substring(gdRootPath.length) : gdPath;
    relative = relative.replace(/^[/\\]+/, "").replace(/\\/g, "/");
    if (!relative) return;
    const parts = relative.split("/");
    const remoteName = parts[0];
    const pathRest = parts.slice(1).join("/");
    const isEdit = document.getElementById("sourceId").value !== "";
    if (!isEdit) {
        const cmdInput = document.getElementById("sourceCmd");
        if (remoteName && cmdInput && !cmdInput.value) {
            cmdInput.value = `${remoteName}:/${pathRest}`;
        }
        const lastPart = parts[parts.length - 1];
        const nameInput = document.getElementById("sourceName");
        if (lastPart && nameInput && !nameInput.value) {
            nameInput.value = lastPart.replace(/[^a-zA-Z0-9_-]/g, "");
        }
    }
}

testRcloneBtn?.addEventListener("click", async () => {
    const path = document.getElementById("sourceCmd")?.value.trim() || "";
    if (!path) return alert("请先输入 rclone 远端路径！");
    if (testRcloneResult) {
        testRcloneResult.style.display = "block";
        testRcloneResult.style.color = "var(--text-muted)";
        testRcloneResult.innerText = "⏳ 正在测试连接...";
    }
    testRcloneBtn.disabled = true;
    try {
        const res = await apiFetch(`/api/rclone/test?path=${encodeURIComponent(path)}`, { method: "POST" });
        const data = res ? await res.json() : null;
        if (res && res.ok) {
            testRcloneResult.style.color = "var(--success)";
            const pv = data.preview?.length ? `\n预览前5项:\n${data.preview.map((f) => " 📄 " + f).join("\n")}` : "\n(连接成功，目录为空)";
            testRcloneResult.innerText = `✅ 连接测试成功！${pv}`;
        } else {
            testRcloneResult.style.color = "var(--danger)";
            testRcloneResult.innerText = `❌ 测试失败: ${(data && data.detail) || "未知错误"}`;
        }
    } catch {
        testRcloneResult.style.color = "var(--danger)";
        testRcloneResult.innerText = "❌ 网络通信错误";
    } finally {
        testRcloneBtn.disabled = false;
    }
});

async function openAddModal() {
    if (modalTitle) modalTitle.innerText = "新增同步源";
    sourceForm?.reset();
    document.getElementById("sourceId").value = "";
    document.getElementById("sourceIsPinned").value = "0";
    const sname = document.getElementById("sourceName");
    if (sname) sname.readOnly = false;
    document.getElementById("sourceSyncMetadata").checked = true;
    document.getElementById("sourceEnabled").checked = true;
    document.getElementById("sourceGroup").value = currentSourceFilter !== "all" ? currentSourceFilter : "others";
    document.getElementById("sourceProtectedSubdirs").value = "";
    if (testRcloneResult) testRcloneResult.style.display = "none";
    sourceModal?.classList.add("show");
    gdSelector.rootPath = gdRootPath;
    strmSelector.rootPath = strmRootPath;
    await gdSelector.init();
    await strmSelector.init();
}

window.openEditModalById = async function (id) {
    const s = sourcesById[id];
    if (!s) return;
    if (modalTitle) modalTitle.innerText = `编辑同步源 · ${s.name}`;
    document.getElementById("sourceId").value = s.id;
    document.getElementById("sourceIsPinned").value = s.is_pinned || 0;
    const sname = document.getElementById("sourceName");
    if (sname) {
        sname.value = s.name;
        sname.readOnly = true;
    }
    document.getElementById("sourceLibraryLabel").value = s.library_label || "";
    sourceGdInput.value = s.gd_path || "";
    sourceStrmInput.value = s.strm_path || "";
    document.getElementById("sourceCmd").value = s.remote_path || "";
    document.getElementById("sourceGroup").value = ["daily", "movies", "series", "others"].includes(s.sync_group) ? s.sync_group : "others";
    document.getElementById("sourceDriveType").value = s.drive_type || "GoogleDrive";
    document.getElementById("sourceSyncMetadata").checked = s.sync_metadata !== 0;
    document.getElementById("sourceEnabled").checked = s.enabled !== 0;
    document.getElementById("sourceProtectedSubdirs").value = Array.isArray(s.protected_subdirs)
        ? s.protected_subdirs.join("\n")
        : "";
    if (testRcloneResult) testRcloneResult.style.display = "none";
    sourceModal?.classList.add("show");
    gdSelector.rootPath = gdRootPath;
    strmSelector.rootPath = strmRootPath;
    await gdSelector.init(s.gd_path);
    await strmSelector.init(s.strm_path);
};

function closeModal() {
    sourceModal?.classList.remove("show");
}

document.getElementById("modalCloseBtn")?.addEventListener("click", closeModal);
document.getElementById("modalCancelBtn")?.addEventListener("click", closeModal);
document.getElementById("addSourceBtn")?.addEventListener("click", openAddModal);

sourceForm?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const id = document.getElementById("sourceId").value;
    const protLines = (document.getElementById("sourceProtectedSubdirs").value || "")
        .split(/\r?\n/)
        .map((x) => x.trim().replace(/^\/+|\/+$/g, ""))
        .filter(Boolean);

    const payload = {
        name: document.getElementById("sourceName").value.trim(),
        library_label: document.getElementById("sourceLibraryLabel").value.trim(),
        gd_path: sourceGdInput.value.trim(),
        strm_path: sourceStrmInput.value.trim(),
        remote_path: document.getElementById("sourceCmd").value.trim(),
        sync_group: document.getElementById("sourceGroup").value || "monthly",
        drive_type: document.getElementById("sourceDriveType").value || "GoogleDrive",
        sync_metadata: document.getElementById("sourceSyncMetadata").checked ? 1 : 0,
        enabled: document.getElementById("sourceEnabled").checked ? 1 : 0,
        is_pinned: parseInt(document.getElementById("sourceIsPinned").value || "0", 10),
        protected_subdirs: protLines,
    };

    const url = id ? `/api/sources/${id}` : "/api/sources";
    const method = id ? "PUT" : "POST";
    const res = await apiFetch(url, {
        method,
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
    });
    if (res && res.ok) {
        closeModal();
        loadSources();
        loadDashboardData();
    } else if (res) {
        const data = await res.json();
        alert(data.detail || "保存失败");
    }
});

// ============================================
// 6. 系统设置与密码管理
// ============================================
async function loadSettings() {
    const res = await apiFetch("/api/settings");
    if (!res || !res.ok) return;
    const d = await res.json();
    document.getElementById("sourceConcurrency").value = d.source_concurrency;
    document.getElementById("workerConcurrency").value = d.worker_concurrency;
    document.getElementById("batchWriteSize").value = d.batch_write_size;
    document.getElementById("syncOtherMode").value = d.sync_other_mode || "all_others";
    document.getElementById("maxDownloadSizeMb").value = d.max_download_size_mb ?? 500;
    document.getElementById("metadataTypes").value = d.metadata_types || "";
    document.getElementById("maxDeleteRatio").value = d.max_delete_ratio ?? 0.20;
    document.getElementById("maxDeleteAbs").value = d.max_delete_abs ?? 200;
    document.getElementById("dailyCronExpression").value = d.daily_cron_expression || "";
    document.getElementById("cronExpression").value = d.cron_expression || "";
    document.getElementById("cronTargetScope").value = d.cron_target_scope || "all";
    document.getElementById("cronForceUpdate").checked = !!d.cron_force_update;
    document.getElementById("notifyEmbyDefault").checked = !!d.notify_emby_default;
    document.getElementById("embyNotifyBatchSize").value = d.emby_notify_batch_size ?? 12;
    document.getElementById("embyNotifyWaveInterval").value = d.emby_notify_wave_interval ?? 10;
    document.getElementById("embyNotifyMaxItems").value = d.emby_notify_max_items ?? 500;
    document.getElementById("embyBase").value = d.emby_base || "";
    document.getElementById("embyApiKey").value = d.emby_api_key || "";

    const hint = document.getElementById("embyEnvHint");
    if (hint) {
        hint.innerText = d.has_emby_env_file
            ? "✅ 已检测到挂载的 EMBY_ENV_FILE 凭据文件，下方地址与 Key 留空将自动继承。"
            : "ℹ️ 如需启用通知，可在此填写 Emby 地址与 API Key，或在 docker-compose.yml 配置 EMBY_ENV_FILE 只读挂载凭据文件。";
    }
}

document.getElementById("settingsForm")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const payload = {
        source_concurrency: parseInt(document.getElementById("sourceConcurrency").value, 10) || 4,
        worker_concurrency: parseInt(document.getElementById("workerConcurrency").value, 10) || 16,
        batch_write_size: parseInt(document.getElementById("batchWriteSize").value, 10) || 1000,
        sync_other_mode: document.getElementById("syncOtherMode").value || "all_others",
        max_download_size_mb: parseInt(document.getElementById("maxDownloadSizeMb").value, 10) || 500,
        metadata_types: document.getElementById("metadataTypes").value || "",
        max_delete_ratio: parseFloat(document.getElementById("maxDeleteRatio").value) || 0.2,
        max_delete_abs: parseInt(document.getElementById("maxDeleteAbs").value, 10) || 200,
        daily_cron_expression: document.getElementById("dailyCronExpression").value.trim(),
        cron_expression: document.getElementById("cronExpression").value.trim(),
        cron_target_scope: document.getElementById("cronTargetScope").value || "all",
        cron_force_update: document.getElementById("cronForceUpdate").checked,
        notify_emby_default: document.getElementById("notifyEmbyDefault").checked,
        emby_notify_batch_size: parseInt(document.getElementById("embyNotifyBatchSize").value, 10) || 12,
        emby_notify_wave_interval: parseFloat(document.getElementById("embyNotifyWaveInterval").value) || 10,
        emby_notify_max_items: parseInt(document.getElementById("embyNotifyMaxItems").value, 10) || 500,
        emby_base: document.getElementById("embyBase").value.trim(),
        emby_api_key: document.getElementById("embyApiKey").value.trim(),
    };
    const res = await apiFetch("/api/settings", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
    });
    if (res && res.ok) {
        alert("系统配置保存成功！定时调度引擎已重新生效。");
        loadSettings();
        loadDashboardData();
    } else if (res) {
        const err = await res.json();
        alert(err.detail || "保存失败");
    }
});

document.getElementById("passwordForm")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const old_password = document.getElementById("oldPassword").value;
    const new_password = document.getElementById("newPassword").value;
    const confirm_password = document.getElementById("confirmPassword").value;
    if (new_password !== confirm_password) return alert("两次输入的新密码不一致！");
    const res = await apiFetch("/api/auth/password", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ old_password, new_password }),
    });
    if (res && res.ok) {
        alert("密码更新成功！");
        document.getElementById("passwordForm").reset();
    } else if (res) {
        const err = await res.json();
        alert(err.detail || "修改密码失败");
    }
});

// ============================================
// 7. 拖拽排序
// ============================================
let draggedItem = null;

function bindDragEvents() {
    if (!sourceGridContainer) return;
    const cards = sourceGridContainer.querySelectorAll(".source-card");
    cards.forEach((card) => {
        card.addEventListener("dragstart", (e) => {
            draggedItem = card;
            card.classList.add("dragging");
            e.dataTransfer.effectAllowed = "move";
        });
        card.addEventListener("dragend", async () => {
            draggedItem?.classList.remove("dragging");
            draggedItem = null;
            const orderedIds = Array.from(sourceGridContainer.querySelectorAll(".source-card")).map((el) =>
                parseInt(el.getAttribute("data-id"), 10)
            );
            await apiFetch("/api/sources/reorder", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ ordered_ids: orderedIds }),
            });
        });
        card.addEventListener("dragover", (e) => {
            e.preventDefault();
            if (draggedItem && draggedItem !== card) {
                const rect = card.getBoundingClientRect();
                if (e.clientX - rect.left > rect.width / 2) {
                    card.parentNode.insertBefore(draggedItem, card.nextSibling);
                } else {
                    card.parentNode.insertBefore(draggedItem, card);
                }
            }
        });
    });
}

// ============================================
// 8. 启动初始化
// ============================================
async function initUI() {
    await loadSystemConfigPaths();

    const sidebarState = localStorage.getItem("sidebarState");
    body.setAttribute("data-sidebar", sidebarState === "collapsed" ? "collapsed" : "expanded");

    const savedTheme = localStorage.getItem("themeState");
    const systemDark = window.matchMedia("(prefers-color-scheme: dark)").matches;
    setTheme(savedTheme === "dark" || (!savedTheme && systemDark) ? "dark" : "light");

    document.querySelectorAll("#sourcesSidebarMenu .sources-sidebar-item").forEach((item) => {
        item.addEventListener("click", () => {
            document.querySelectorAll("#sourcesSidebarMenu .sources-sidebar-item").forEach((el) => el.classList.remove("active"));
            item.classList.add("active");
            currentSourceFilter = item.getAttribute("data-filter") || "all";
            loadSources();
        });
    });

    updateDryRunButtonLabels();
    loadDashboardData();
    statusInterval = setInterval(loadDashboardData, 4000);
}

initUI();
