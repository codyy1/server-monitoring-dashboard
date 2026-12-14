(() => {
  const PREFS_KEY = "server_monitor_prefs_v1";
  function loadPrefs() {
    try {
      return JSON.parse(localStorage.getItem(PREFS_KEY) || "{}");
    } catch {
      return {};
    }
  }
  function savePrefs() {
    try {
      localStorage.setItem(
        PREFS_KEY,
        JSON.stringify({
          theme: document.documentElement.getAttribute("data-theme") || "light",
          viewMode,
          activeMetric,
          activeNode,
          pollIntervalMs,
          browserAlertsEnabled,
        })
      );
    } catch {
      // ignore storage quota errors
    }
  }

  const prefs = loadPrefs();
  let pollTimer = null;
  let pollingActive = true;
  let pollIntervalMs = Number(prefs.pollIntervalMs) || 2000;
  let chartWindow = "live";
  let historyRange = "15m";
  let activeMetric = prefs.activeMetric || "cpu";
  let activeNode = prefs.activeNode || "wsl";
  let viewMode = prefs.viewMode || "focused"; // "focused" | "cores" | "grid"
  let logSource = "wsl"; // "wsl" | "vm"
  let browserAlertsEnabled = Boolean(prefs.browserAlertsEnabled);

  if (prefs.theme === "dark" || prefs.theme === "light") {
    document.documentElement.setAttribute("data-theme", prefs.theme);
  }

  let latestMetrics = null;
  let latestDb = null;
  let latestRules = {
    cpu_warn: 75,
    mem_warn: 80,
    disk_warn: 85,
    cpu_crit: 90,
    mem_crit: 92,
    disk_crit: 95,
    cooldown_seconds: 300,
    retention_days: 7,
    webhook_url: "",
  };
  let latestProcesses = [];
  let latestServers = [];
  let latestServices = [];
  let latestSnapshots = [];
  let latestLogLines = [];
  let seenAlertIds = new Set();
  let alertsInitialized = false;

  // Separate rolling streams per node so switching WSL <-> VM preserves curves
  const liveStreams = { wsl: [], vm: [] };
  const seededNode = { wsl: false, vm: false };

  let mainHoveredIndex = null;
  let historyHoveredIndex = null;
  let analyticsHoverIndex = null;
  let analyticsRange = "24h";
  let analyticsHost = "all";
  let latestAnalytics = null;
  let selectedProcess = null;
  let sigtermArmedPid = null;

  const MAX_LIVE_SAMPLES = 60;
  const RANGE_LABELS = {
    live: "live stream",
    "15m": "last 15 min",
    "1h": "last 1 hour",
    "24h": "last 24 hours",
  };

  function esc(value) {
    return String(value ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function cssVar(name, fallback) {
    return getComputedStyle(document.documentElement).getPropertyValue(name).trim() || fallback;
  }

  function shortTime(ts) {
    if (!ts) return "";
    const parts = String(ts).split(" ");
    return parts.length > 1 ? parts[1] : String(ts);
  }

  function niceCeiling(maxVal, minCeil) {
    const raw = Math.max(minCeil, maxVal * 1.25);
    if (raw <= 5) return Math.ceil(raw);
    if (raw <= 25) return Math.ceil(raw / 5) * 5;
    if (raw <= 100) return Math.ceil(raw / 10) * 10;
    if (raw <= 500) return Math.ceil(raw / 50) * 50;
    return Math.ceil(raw / 100) * 100;
  }

  function prepCanvas(canvas, fallbackW, fallbackH) {
    if (!canvas) return null;
    const rect = canvas.getBoundingClientRect();
    const cssW = Math.max(48, Math.floor(rect.width || fallbackW));
    const cssH = Math.max(32, Math.floor(rect.height || fallbackH));
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    if (canvas.width !== cssW * dpr || canvas.height !== cssH * dpr) {
      canvas.width = cssW * dpr;
      canvas.height = cssH * dpr;
    }
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    return { ctx, w: cssW, h: cssH };
  }

  function currentStream() {
    return liveStreams[activeNode] || liveStreams.wsl;
  }

  const els = {
    globalHealthDot: document.getElementById("global-health-dot"),
    plainHealthSummary: document.getElementById("plain-health-summary"),
    hostIdentity: document.getElementById("host-identity"),
    nodeSelect: document.getElementById("node-select"),
    pollInterval: document.getElementById("poll-interval"),
    themeToggleBtn: document.getElementById("theme-toggle-btn"),
    togglePollBtn: document.getElementById("toggle-poll-btn"),
    recordSnapshotBtn: document.getElementById("record-snapshot-btn"),
    errorBanner: document.getElementById("error-banner"),
    errorBannerText: document.getElementById("error-banner-text"),

    archWslBadge: document.getElementById("arch-wsl-badge"),
    archWslDetail: document.getElementById("arch-wsl-detail"),
    archBridgeBadge: document.getElementById("arch-bridge-badge"),
    archBridgeDetail: document.getElementById("arch-bridge-detail"),
    archVmBadge: document.getElementById("arch-vm-badge"),
    archVmDetail: document.getElementById("arch-vm-detail"),

    navServerCount: document.getElementById("nav-server-count"),
    navServiceCount: document.getElementById("nav-service-count"),
    navAlertCount: document.getElementById("nav-alert-count"),
    navHistoryCount: document.getElementById("nav-history-count"),

    sparkCards: Array.from(document.querySelectorAll(".spark-card")),
    sparkCpu: document.getElementById("spark-cpu"),
    sparkMem: document.getElementById("spark-mem"),
    sparkDisk: document.getElementById("spark-disk"),
    sparkNet: document.getElementById("spark-net"),
    sparkDb: document.getElementById("spark-db"),

    cpuPercentVal: document.getElementById("cpu-percent-val"),
    sparkCpuSub: document.getElementById("spark-cpu-sub"),
    memPercentVal: document.getElementById("mem-percent-val"),
    sparkMemSub: document.getElementById("spark-mem-sub"),
    diskPercentVal: document.getElementById("disk-percent-val"),
    sparkDiskSub: document.getElementById("spark-disk-sub"),
    netRateVal: document.getElementById("net-rate-val"),
    sparkNetSub: document.getElementById("spark-net-sub"),
    kpiDbLatency: document.getElementById("kpi-db-latency"),
    sparkDbSub: document.getElementById("spark-db-sub"),

    stageHeading: document.getElementById("stage-heading"),
    stageStatusBadge: document.getElementById("stage-status-badge"),
    stageSubtitle: document.getElementById("stage-subtitle"),
    viewFocusedBtn: document.getElementById("view-focused-btn"),
    viewCoresBtn: document.getElementById("view-cores-btn"),
    viewGridBtn: document.getElementById("view-grid-btn"),
    chartRangeSelect: document.getElementById("chart-range-select"),
    stageFocusedView: document.getElementById("stage-focused-view"),
    stageCoresView: document.getElementById("stage-cores-view"),
    stageGridView: document.getElementById("stage-grid-view"),

    mainGraphMetricLabel: document.getElementById("main-graph-metric-label"),
    mainGraphMinMax: document.getElementById("main-graph-minmax"),
    mainGraphScale: document.getElementById("main-graph-scale"),
    perfMainChart: document.getElementById("perf-main-chart"),
    mainGraphTimeStart: document.getElementById("main-graph-time-start"),
    mainGraphHoverHint: document.getElementById("main-graph-hover-hint"),
    mainGraphTimeEnd: document.getElementById("main-graph-time-end"),

    specLabel1: document.getElementById("spec-label-1"),
    specVal1: document.getElementById("spec-val-1"),
    specLabel2: document.getElementById("spec-label-2"),
    specVal2: document.getElementById("spec-val-2"),
    specLabel3: document.getElementById("spec-label-3"),
    specVal3: document.getElementById("spec-val-3"),
    specLabel4: document.getElementById("spec-label-4"),
    specVal4: document.getElementById("spec-val-4"),

    gridCpuVal: document.getElementById("grid-cpu-val"),
    gridMemVal: document.getElementById("grid-mem-val"),
    gridNetVal: document.getElementById("grid-net-val"),
    gridDbVal: document.getElementById("grid-db-val"),
    gridChartCpu: document.getElementById("grid-chart-cpu"),
    gridChartMem: document.getElementById("grid-chart-mem"),
    gridChartNet: document.getElementById("grid-chart-net"),
    gridChartDb: document.getElementById("grid-chart-db"),

    vmDbPillBadge: document.getElementById("vm-db-pill-badge"),
    allocCpuVal: document.getElementById("alloc-cpu-val"),
    allocCpuThr: document.getElementById("alloc-cpu-thr"),
    allocCpuCrit: document.getElementById("alloc-cpu-crit"),
    cpuMeterBar: document.getElementById("cpu-meter-bar"),
    cpuFill: document.getElementById("cpu-fill"),
    allocMemVal: document.getElementById("alloc-mem-val"),
    allocMemThr: document.getElementById("alloc-mem-thr"),
    allocMemCrit: document.getElementById("alloc-mem-crit"),
    memMeterBar: document.getElementById("mem-meter-bar"),
    memFill: document.getElementById("mem-fill"),
    memFreeVal: document.getElementById("mem-free-val"),
    swapUsedVal: document.getElementById("swap-used-val"),
    allocDiskVal: document.getElementById("alloc-disk-val"),
    allocDiskThr: document.getElementById("alloc-disk-thr"),
    allocDiskCrit: document.getElementById("alloc-disk-crit"),
    diskMeterBar: document.getElementById("disk-meter-bar"),
    diskFill: document.getElementById("disk-fill"),
    diskFreeVal: document.getElementById("disk-free-val"),
    diskMountsCount: document.getElementById("disk-mounts-count"),
    allocNetVal: document.getElementById("alloc-net-val"),
    netRxShare: document.getElementById("net-rx-share"),
    netTxShare: document.getElementById("net-tx-share"),
    netRxTxVal: document.getElementById("net-rx-tx-val"),
    netIpsVal: document.getElementById("net-ips-val"),
    mountsList: document.getElementById("mounts-list"),
    interfacesList: document.getElementById("interfaces-list"),

    procFilterInput: document.getElementById("proc-filter-input"),
    processTbody: document.getElementById("process-tbody"),
    procInspector: document.getElementById("proc-inspector"),
    piTitle: document.getElementById("pi-title"),
    piMeta: document.getElementById("pi-meta"),
    piCmdline: document.getElementById("pi-cmdline"),
    piNote: document.getElementById("pi-note"),
    piSigtermBtn: document.getElementById("pi-sigterm-btn"),
    piCloseBtn: document.getElementById("pi-close-btn"),

    fleetSummaryBadge: document.getElementById("fleet-summary-badge"),
    probeServersBtn: document.getElementById("probe-servers-btn"),
    serversTbody: document.getElementById("servers-tbody"),
    addServerForm: document.getElementById("add-server-form"),
    addServerHeading: document.getElementById("add-server-heading"),
    serverFormHelper: document.getElementById("server-form-helper"),
    srvEditId: document.getElementById("srv-edit-id"),
    saveServerBtn: document.getElementById("save-server-btn"),
    cancelServerEditBtn: document.getElementById("cancel-server-edit-btn"),

    probeServicesBtn: document.getElementById("probe-services-btn"),
    servicesLatencyChart: document.getElementById("services-latency-chart"),
    servicesTbody: document.getElementById("services-tbody"),
    addServiceForm: document.getElementById("add-service-form"),
    addServiceHeading: document.getElementById("add-service-heading"),
    serviceFormHelper: document.getElementById("service-form-helper"),
    svcEditId: document.getElementById("svc-edit-id"),
    saveServiceBtn: document.getElementById("save-service-btn"),
    cancelServiceEditBtn: document.getElementById("cancel-service-edit-btn"),

    alertsTbody: document.getElementById("alerts-tbody"),
    browserNotifyBtn: document.getElementById("browser-notify-btn"),
    ackAllAlertsBtn: document.getElementById("ack-all-alerts-btn"),
    triggerTestAlertBtn: document.getElementById("trigger-test-alert-btn"),
    alertRulesForm: document.getElementById("alert-rules-form"),
    ruleCpu: document.getElementById("rule-cpu"),
    ruleCpuCrit: document.getElementById("rule-cpu-crit"),
    ruleMem: document.getElementById("rule-mem"),
    ruleMemCrit: document.getElementById("rule-mem-crit"),
    ruleDisk: document.getElementById("rule-disk"),
    ruleDiskCrit: document.getElementById("rule-disk-crit"),
    ruleCooldown: document.getElementById("rule-cooldown"),
    ruleRetention: document.getElementById("rule-retention"),
    ruleWebhook: document.getElementById("rule-webhook"),
    testWebhookBtn: document.getElementById("test-webhook-btn"),
    webhookStatusNote: document.getElementById("webhook-status-note"),
    rulesSavedBadge: document.getElementById("rules-saved-badge"),

    historyHoverReadout: document.getElementById("history-hover-readout"),
    historyTrendChart: document.getElementById("history-trend-chart"),
    historyRangeSelect: document.getElementById("history-range-select"),
    historyCountLabel: document.getElementById("history-count-label"),
    dbSizeBadge: document.getElementById("db-size-badge"),
    pruneDbBtn: document.getElementById("prune-db-btn"),
    historyTbody: document.getElementById("history-tbody"),
    exportCsvBtn: document.getElementById("export-csv-btn"),
    exportJsonBtn: document.getElementById("export-json-btn"),

    dbModeBadge: document.getElementById("db-mode-badge"),
    dbEndpointVal: document.getElementById("db-endpoint-val"),
    dbTcpVal: document.getElementById("db-tcp-val"),
    dbAuthVal: document.getElementById("db-auth-val"),
    dbLatencyVal: document.getElementById("db-latency-val"),
    dbRowsVal: document.getElementById("db-rows-val"),
    dbErrorNote: document.getElementById("db-error-note"),
    dbConfigForm: document.getElementById("db-config-form"),
    dbHostInput: document.getElementById("db-host-input"),
    dbPortInput: document.getElementById("db-port-input"),
    dbUserInput: document.getElementById("db-user-input"),
    dbPassInput: document.getElementById("db-pass-input"),
    dbNameInput: document.getElementById("db-name-input"),

    logSrcWsl: document.getElementById("log-src-wsl"),
    logSrcVm: document.getElementById("log-src-vm"),
    logFilterInput: document.getElementById("log-filter-input"),
    refreshLogsBtn: document.getElementById("refresh-logs-btn"),
    logConsoleOutput: document.getElementById("log-console-output"),

    // Analytics tab
    analyticsHostSelect: document.getElementById("analytics-host-select"),
    analyticsRangeSelect: document.getElementById("analytics-range-select"),
    analyticsSamplesBadge: document.getElementById("analytics-samples-badge"),
    refreshAnalyticsBtn: document.getElementById("refresh-analytics-btn"),
    exportAnalyticsBtn: document.getElementById("export-analytics-btn"),
    anHealthBadge: document.getElementById("an-health-badge"),
    anHealthScore: document.getElementById("an-health-score"),
    anUptimeSub: document.getElementById("an-uptime-sub"),
    anCpuPeak: document.getElementById("an-cpu-peak"),
    anCpuP95: document.getElementById("an-cpu-p95"),
    anCpuSub: document.getElementById("an-cpu-sub"),
    anMemPeak: document.getElementById("an-mem-peak"),
    anMemP95: document.getElementById("an-mem-p95"),
    anMemSub: document.getElementById("an-mem-sub"),
    anAnomaliesPill: document.getElementById("an-anomalies-pill"),
    anIncidentsTotal: document.getElementById("an-incidents-total"),
    anMttrSub: document.getElementById("an-mttr-sub"),
    anTrendHover: document.getElementById("an-trend-hover"),
    anAnomalyChart: document.getElementById("analytics-anomaly-chart"),
    anPercentileChart: document.getElementById("analytics-percentile-chart"),
    anHostLegend: document.getElementById("an-host-legend"),
    anHostChart: document.getElementById("analytics-host-chart"),
    anDistChart: document.getElementById("analytics-dist-chart"),
    anForecastChart: document.getElementById("analytics-forecast-chart"),
    anSpikesCount: document.getElementById("an-spikes-count"),
    anAnomaliesTbody: document.getElementById("an-anomalies-tbody"),
    anIncMttrBadge: document.getElementById("an-inc-mttr-badge"),
    anIncCrit: document.getElementById("an-inc-crit"),
    anIncWarn: document.getElementById("an-inc-warn"),
    anIncAuto: document.getElementById("an-inc-auto"),
    anIncManual: document.getElementById("an-inc-manual"),
    anIncidentMetricBars: document.getElementById("an-incident-metric-bars"),

    sidebarAuthBar: document.getElementById("sidebar-auth-bar"),
    authUserLabel: document.getElementById("auth-user-label"),
    logoutBtn: document.getElementById("logout-btn"),

    lastUpdatedVal: document.getElementById("last-updated-val"),
  };

  if (els.pollInterval) {
    els.pollInterval.value = String(pollIntervalMs);
  }

  function formatUptime(sec) {
    const hrs = Math.floor(sec / 3600);
    const mins = Math.floor((sec % 3600) / 60);
    const secs = sec % 60;
    if (hrs > 0) return `${hrs}h ${mins}m ${secs}s`;
    if (mins > 0) return `${mins}m ${secs}s`;
    return `${secs}s`;
  }

  // Tab switching
  const tabButtons = Array.from(document.querySelectorAll(".tab-btn"));
  const tabPanels = Array.from(document.querySelectorAll(".tab-panel"));
  function switchTab(targetId) {
    tabButtons.forEach((b) => {
      const active = b.getAttribute("data-target") === targetId;
      b.classList.toggle("active", active);
      b.setAttribute("aria-selected", String(active));
    });
    tabPanels.forEach((p) => {
      p.classList.toggle("hidden", p.id !== targetId);
    });
    mainHoveredIndex = null;
    historyHoveredIndex = null;
    analyticsHoverIndex = null;
    if (targetId === "panel-logs") {
      fetchLogs();
    }
    if (targetId === "panel-analytics") {
      fetchAnalytics();
    }
    requestAnimationFrame(() => redrawAllVisibleCharts());
  }

  tabButtons.forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.getAttribute("data-target")));
  });

  // Theme toggle
  function syncThemeButton() {
    const cur = document.documentElement.getAttribute("data-theme") || "light";
    els.themeToggleBtn.textContent = cur === "light" ? "Dark mode" : "Light mode";
  }
  syncThemeButton();

  els.themeToggleBtn.addEventListener("click", () => {
    const html = document.documentElement;
    const next = html.getAttribute("data-theme") === "light" ? "dark" : "light";
    html.setAttribute("data-theme", next);
    syncThemeButton();
    savePrefs();
    redrawAllVisibleCharts();
  });

  // Node selector
  els.nodeSelect.addEventListener("change", (e) => {
    activeNode = e.target.value || "wsl";
    selectedProcess = null;
    sigtermArmedPid = null;
    els.procInspector.classList.add("hidden");
    mainHoveredIndex = null;
    savePrefs();
    fetchDashboard();
  });

  // Resource selector rail
  function selectSparkMetric(metric) {
    activeMetric = metric;
    els.sparkCards.forEach((c) => {
      const selected = c.getAttribute("data-metric") === metric;
      c.classList.toggle("active", selected);
      c.setAttribute("aria-selected", String(selected));
    });
    savePrefs();
  }
  selectSparkMetric(activeMetric);

  els.sparkCards.forEach((card) => {
    card.addEventListener("click", () => {
      selectSparkMetric(card.getAttribute("data-metric") || "cpu");
      if (viewMode !== "focused") {
        setViewMode("focused");
      }
      mainHoveredIndex = null;
      updateStageMetadata();
      drawMainStage();
    });
  });

  function setViewMode(mode) {
    viewMode = mode;
    const isFocused = mode === "focused";
    const isCores = mode === "cores";
    const isGrid = mode === "grid";

    els.viewFocusedBtn.classList.toggle("active", isFocused);
    els.viewFocusedBtn.setAttribute("aria-pressed", String(isFocused));
    els.viewCoresBtn.classList.toggle("active", isCores);
    els.viewCoresBtn.setAttribute("aria-pressed", String(isCores));
    els.viewGridBtn.classList.toggle("active", isGrid);
    els.viewGridBtn.setAttribute("aria-pressed", String(isGrid));

    els.stageFocusedView.classList.toggle("hidden", !isFocused);
    els.stageCoresView.classList.toggle("hidden", !isCores);
    els.stageGridView.classList.toggle("hidden", !isGrid);

    savePrefs();
    updateStageMetadata();
    requestAnimationFrame(() => drawMainStage());
  }

  els.viewFocusedBtn.addEventListener("click", () => setViewMode("focused"));
  els.viewCoresBtn.addEventListener("click", () => setViewMode("cores"));
  els.viewGridBtn.addEventListener("click", () => setViewMode("grid"));
  setViewMode(viewMode);

  // Desktop notifications toggle
  function syncNotifyBtn() {
    if (!("Notification" in window)) {
      els.browserNotifyBtn.textContent = "Desktop alerts: Unsupported";
      els.browserNotifyBtn.disabled = true;
      return;
    }
    const granted = Notification.permission === "granted" && browserAlertsEnabled;
    els.browserNotifyBtn.textContent = granted ? "Desktop alerts: On" : "Desktop alerts: Off";
  }
  syncNotifyBtn();

  els.browserNotifyBtn.addEventListener("click", async () => {
    if (!("Notification" in window)) return;
    if (browserAlertsEnabled) {
      browserAlertsEnabled = false;
      savePrefs();
      syncNotifyBtn();
      return;
    }
    const perm = Notification.permission === "granted" ? "granted" : await Notification.requestPermission();
    browserAlertsEnabled = perm === "granted";
    savePrefs();
    syncNotifyBtn();
  });

  function maybeNotifyAlerts(alerts) {
    if (!alertsInitialized) {
      alerts.forEach((a) => seenAlertIds.add(a.id));
      alertsInitialized = true;
      return;
    }
    alerts.forEach((a) => {
      if (!seenAlertIds.has(a.id)) {
        seenAlertIds.add(a.id);
        if (browserAlertsEnabled && "Notification" in window && Notification.permission === "granted" && !a.acknowledged) {
          new Notification(`[${a.severity}] ${a.server_name} — ${a.metric_name}`, {
            body: a.message,
          });
        }
      }
    });
  }

  function getSeriesData(metricKey) {
    const useDbHistory =
      chartWindow !== "live" &&
      activeNode === "wsl" &&
      (metricKey === "cpu" || metricKey === "mem" || metricKey === "disk");

    if (useDbHistory) {
      const ordered = [...latestSnapshots].reverse();
      return ordered.map((r) => ({
        ts: r.recorded_at,
        v:
          metricKey === "cpu"
            ? Number(r.cpu_percent || 0)
            : metricKey === "mem"
              ? Number(r.mem_percent || 0)
              : Number(r.disk_percent || 0),
        v2: null,
      }));
    }

    return currentStream().map((s) => {
      if (metricKey === "cpu") return { ts: s.ts, v: s.cpu, v2: null };
      if (metricKey === "mem") return { ts: s.ts, v: s.mem, v2: null };
      if (metricKey === "disk") return { ts: s.ts, v: s.disk, v2: null };
      if (metricKey === "net") return { ts: s.ts, v: s.rx, v2: s.tx };
      return { ts: s.ts, v: s.dbMs, v2: null };
    });
  }

  function metricConfig(metricKey) {
    const authed = Boolean(latestDb && (latestDb.db_authenticated ?? latestDb.mysql_authenticated));
    if (metricKey === "cpu") {
      return {
        title: "CPU",
        axisLabel: "% Utilization",
        unit: "%",
        fixedMax: 100,
        minCeil: 100,
        stroke: cssVar("--series-cpu", "#0055ff"),
        fill: cssVar("--series-cpu-fill", "rgba(0,85,255,0.11)"),
        warnThr: Number(latestRules.cpu_warn || 75),
        critThr: Number(latestRules.cpu_crit || 90),
      };
    }
    if (metricKey === "mem") {
      return {
        title: "Memory",
        axisLabel: "% Memory in use",
        unit: "%",
        fixedMax: 100,
        minCeil: 100,
        stroke: cssVar("--series-mem", "#0f766e"),
        fill: cssVar("--series-mem-fill", "rgba(15,118,110,0.11)"),
        warnThr: Number(latestRules.mem_warn || 80),
        critThr: Number(latestRules.mem_crit || 92),
      };
    }
    if (metricKey === "disk") {
      return {
        title: "Disk (/)",
        axisLabel: "% Capacity used",
        unit: "%",
        fixedMax: 100,
        minCeil: 100,
        stroke: cssVar("--series-disk", "#18181b"),
        fill: cssVar("--series-disk-fill", "rgba(24,24,27,0.08)"),
        warnThr: Number(latestRules.disk_warn || 85),
        critThr: Number(latestRules.disk_crit || 95),
      };
    }
    if (metricKey === "net") {
      return {
        title: "Network",
        axisLabel: "Throughput (KB/s) — RX solid, TX dashed",
        unit: " KB/s",
        fixedMax: null,
        minCeil: 10,
        stroke: cssVar("--series-net-rx", "#0284c7"),
        fill: cssVar("--series-net-rx-fill", "rgba(2,132,199,0.10)"),
        stroke2: cssVar("--series-net-tx", "#64748b"),
        warnThr: null,
        critThr: null,
      };
    }
    return {
      title: "VM SQLite RPC",
      axisLabel: "Round-trip latency (ms)",
      unit: " ms",
      fixedMax: null,
      minCeil: 25,
      stroke: authed ? cssVar("--series-db", "#15803d") : cssVar("--status-warn", "#92400e"),
      fill: authed ? cssVar("--series-db-fill", "rgba(21,128,61,0.10)") : "rgba(146,64,14,0.10)",
      warnThr: null,
      critThr: null,
    };
  }

  function drawSparkline(canvas, metricKey) {
    const info = prepCanvas(canvas, 64, 42);
    if (!info) return;
    const { ctx, w, h } = info;
    ctx.clearRect(0, 0, w, h);

    const gridColor = cssVar("--chart-grid", "#ececf0");
    const cfg = metricConfig(metricKey);
    const pts = currentStream()
      .slice(-30)
      .map((s) => {
        if (metricKey === "cpu") return { v: s.cpu, v2: null };
        if (metricKey === "mem") return { v: s.mem, v2: null };
        if (metricKey === "disk") return { v: s.disk, v2: null };
        if (metricKey === "net") return { v: s.rx, v2: s.tx };
        return { v: s.dbMs, v2: null };
      });

    ctx.strokeStyle = gridColor;
    ctx.lineWidth = 1;
    for (let i = 1; i < 3; i++) {
      const y = Math.round((h / 3) * i) + 0.5;
      ctx.beginPath();
      ctx.moveTo(0, y);
      ctx.lineTo(w, y);
      ctx.stroke();
    }
    for (let i = 1; i < 4; i++) {
      const x = Math.round((w / 4) * i) + 0.5;
      ctx.beginPath();
      ctx.moveTo(x, 0);
      ctx.lineTo(x, h);
      ctx.stroke();
    }

    if (pts.length === 0) return;

    const maxVal = cfg.fixedMax
      ? cfg.fixedMax
      : niceCeiling(Math.max(...pts.map((p) => Math.max(p.v, p.v2 || 0)), 0), cfg.minCeil);

    const pad = 2;
    const plotH = h - pad * 2;
    const xAt = (idx) => (pts.length === 1 ? w - pad : (idx / (pts.length - 1)) * w);
    const yAt = (val) => h - pad - (Math.min(maxVal, Math.max(0, val)) / maxVal) * plotH;

    if (pts.length > 1) {
      ctx.beginPath();
      ctx.moveTo(xAt(0), h);
      pts.forEach((p, i) => ctx.lineTo(xAt(i), yAt(p.v)));
      ctx.lineTo(xAt(pts.length - 1), h);
      ctx.closePath();
      ctx.fillStyle = cfg.fill;
      ctx.fill();

      ctx.strokeStyle = cfg.stroke;
      ctx.lineWidth = 1.5;
      ctx.lineJoin = "round";
      ctx.beginPath();
      pts.forEach((p, i) => {
        if (i === 0) ctx.moveTo(xAt(i), yAt(p.v));
        else ctx.lineTo(xAt(i), yAt(p.v));
      });
      ctx.stroke();

      if (cfg.stroke2) {
        ctx.save();
        ctx.strokeStyle = cfg.stroke2;
        ctx.lineWidth = 1.25;
        ctx.setLineDash([3, 2]);
        ctx.beginPath();
        pts.forEach((p, i) => {
          if (i === 0) ctx.moveTo(xAt(i), yAt(p.v2 || 0));
          else ctx.lineTo(xAt(i), yAt(p.v2 || 0));
        });
        ctx.stroke();
        ctx.restore();
      }
    } else {
      ctx.fillStyle = cfg.stroke;
      ctx.beginPath();
      ctx.arc(w / 2, yAt(pts[0].v), 2.5, 0, Math.PI * 2);
      ctx.fill();
    }
  }

  function drawTaskManagerGraph(canvas, metricKey, options = {}) {
    const compact = Boolean(options.compact);
    const hoverIdx = options.hoverIndex ?? null;
    const info = prepCanvas(canvas, compact ? 400 : 840, compact ? 150 : 295);
    if (!info) return null;
    const { ctx, w, h } = info;
    ctx.clearRect(0, 0, w, h);

    const gridColor = cssVar("--chart-grid", "#ececf0");
    const axisColor = cssVar("--chart-axis", "#d4d4d8");
    const mutedColor = cssVar("--text-muted", "#63636b");
    const canvasBg = cssVar("--bg-canvas", "#ffffff");
    const warnColor = cssVar("--status-warn", "#92400e");
    const critColor = cssVar("--series-threshold", "#dc2626");
    const cfg = metricConfig(metricKey);
    const data = getSeriesData(metricKey);

    const padL = compact ? 34 : 44;
    const padR = 10;
    const padT = 10;
    const padB = compact ? 10 : 12;
    const plotW = w - padL - padR;
    const plotH = h - padT - padB;

    const maxVal = cfg.fixedMax
      ? cfg.fixedMax
      : niceCeiling(Math.max(...data.map((d) => Math.max(d.v, d.v2 || 0)), 0), cfg.minCeil);

    const rows = 4;
    const cols = compact ? 8 : 12;

    ctx.strokeStyle = gridColor;
    ctx.lineWidth = 1;
    for (let r = 0; r <= rows; r++) {
      const y = Math.round(padT + (plotH / rows) * r) + 0.5;
      ctx.beginPath();
      ctx.moveTo(padL, y);
      ctx.lineTo(w - padR, y);
      ctx.stroke();
    }
    for (let c = 0; c <= cols; c++) {
      const x = Math.round(padL + (plotW / cols) * c) + 0.5;
      ctx.beginPath();
      ctx.moveTo(x, padT);
      ctx.lineTo(x, padT + plotH);
      ctx.stroke();
    }

    ctx.fillStyle = mutedColor;
    ctx.font = '10.5px "IBM Plex Mono", monospace';
    ctx.textAlign = "right";
    for (let r = 0; r <= rows; r++) {
      const pct = 1 - r / rows;
      const val = maxVal * pct;
      const y = padT + (plotH / rows) * r + 3.5;
      const label = cfg.unit === "%" ? `${Math.round(val)}%` : `${Math.round(val)}`;
      ctx.fillText(label, padL - 6, y);
    }
    ctx.textAlign = "left";

    // Draw Warn & Critical threshold lines
    const drawThreshold = (thrVal, color, label) => {
      if (thrVal === null || thrVal <= 0 || thrVal > maxVal) return;
      const ty = Math.round(padT + plotH - (thrVal / maxVal) * plotH) + 0.5;
      ctx.save();
      ctx.strokeStyle = color;
      ctx.lineWidth = 1;
      ctx.setLineDash([4, 4]);
      ctx.beginPath();
      ctx.moveTo(padL, ty);
      ctx.lineTo(w - padR, ty);
      ctx.stroke();
      if (!compact) {
        ctx.fillStyle = color;
        ctx.font = '10px "IBM Plex Mono", monospace';
        ctx.textAlign = "right";
        ctx.fillText(label, w - padR - 4, ty - 3);
      }
      ctx.restore();
    };

    drawThreshold(cfg.warnThr, warnColor, `Warn ${cfg.warnThr}%`);
    if (cfg.critThr && cfg.critThr !== cfg.warnThr) {
      drawThreshold(cfg.critThr, critColor, `Crit ${cfg.critThr}%`);
    }

    if (data.length === 0) {
      ctx.fillStyle = mutedColor;
      ctx.font = '12.5px "Plus Jakarta Sans", sans-serif';
      ctx.textAlign = "center";
      ctx.fillText("Waiting for live telemetry samples...", padL + plotW / 2, padT + plotH / 2);
      ctx.textAlign = "left";
      return { maxVal, data };
    }

    const xAt = (idx) => (data.length === 1 ? padL + plotW : padL + (idx / (data.length - 1)) * plotW);
    const yAt = (val) => padT + plotH - (Math.min(maxVal, Math.max(0, val)) / maxVal) * plotH;

    if (data.length > 1) {
      const grad = ctx.createLinearGradient(0, padT, 0, padT + plotH);
      grad.addColorStop(0, cfg.fill);
      grad.addColorStop(1, "rgba(0,0,0,0)");
      ctx.beginPath();
      ctx.moveTo(xAt(0), padT + plotH);
      data.forEach((d, i) => ctx.lineTo(xAt(i), yAt(d.v)));
      ctx.lineTo(xAt(data.length - 1), padT + plotH);
      ctx.closePath();
      ctx.fillStyle = grad;
      ctx.fill();

      ctx.strokeStyle = cfg.stroke;
      ctx.lineWidth = compact ? 1.75 : 2;
      ctx.lineJoin = "round";
      ctx.lineCap = "round";
      ctx.beginPath();
      data.forEach((d, i) => {
        if (i === 0) ctx.moveTo(xAt(i), yAt(d.v));
        else ctx.lineTo(xAt(i), yAt(d.v));
      });
      ctx.stroke();

      if (cfg.stroke2) {
        ctx.save();
        ctx.strokeStyle = cfg.stroke2;
        ctx.lineWidth = 1.6;
        ctx.setLineDash([5, 4]);
        ctx.beginPath();
        data.forEach((d, i) => {
          if (i === 0) ctx.moveTo(xAt(i), yAt(d.v2 || 0));
          else ctx.lineTo(xAt(i), yAt(d.v2 || 0));
        });
        ctx.stroke();
        ctx.restore();
      }
    }

    const last = data[data.length - 1];
    ctx.save();
    ctx.fillStyle = cfg.stroke;
    ctx.strokeStyle = canvasBg;
    ctx.lineWidth = 2;
    ctx.beginPath();
    ctx.arc(xAt(data.length - 1), yAt(last.v), compact ? 3 : 4, 0, Math.PI * 2);
    ctx.fill();
    ctx.stroke();
    ctx.restore();

    if (hoverIdx !== null && hoverIdx >= 0 && hoverIdx < data.length) {
      const pt = data[hoverIdx];
      const hx = Math.round(xAt(hoverIdx)) + 0.5;
      ctx.save();
      ctx.strokeStyle = axisColor;
      ctx.lineWidth = 1;
      ctx.setLineDash([2, 3]);
      ctx.beginPath();
      ctx.moveTo(hx, padT);
      ctx.lineTo(hx, padT + plotH);
      ctx.stroke();
      ctx.restore();

      ctx.save();
      ctx.fillStyle = cfg.stroke;
      ctx.strokeStyle = canvasBg;
      ctx.lineWidth = 2;
      ctx.beginPath();
      ctx.arc(hx, yAt(pt.v), 5, 0, Math.PI * 2);
      ctx.fill();
      ctx.stroke();
      if (cfg.stroke2 && pt.v2 !== null) {
        ctx.fillStyle = canvasBg;
        ctx.strokeStyle = cfg.stroke2;
        ctx.lineWidth = 2;
        ctx.beginPath();
        ctx.arc(hx, yAt(pt.v2), 4, 0, Math.PI * 2);
        ctx.fill();
        ctx.stroke();
      }
      ctx.restore();
    }

    return { maxVal, data };
  }

  // Per-Core Logical Processors Grid (Task Manager style)
  function drawLogicalCoresGrid() {
    const stream = currentStream();
    const coreCount =
      (latestMetrics && Array.isArray(latestMetrics.cpu_per_core) && latestMetrics.cpu_per_core.length) ||
      (latestMetrics && latestMetrics.host && latestMetrics.host.cpu_cores) ||
      1;

    // Ensure DOM cards match core count
    if (els.stageCoresView.children.length !== coreCount) {
      els.stageCoresView.innerHTML = Array.from({ length: coreCount }, (_, i) => `
        <article class="core-graph-card">
          <div class="mini-graph-head">
            <h3>CPU ${i}</h3>
            <span class="mono-value mini-graph-val" id="core-val-${i}">--%</span>
          </div>
          <div class="tm-canvas-frame">
            <canvas id="core-canvas-${i}" width="220" height="108" aria-label="CPU core ${i} graph"></canvas>
          </div>
        </article>
      `).join("");
    }

    const stroke = cssVar("--series-cpu", "#0055ff");
    const fill = cssVar("--series-cpu-fill", "rgba(0,85,255,0.11)");
    const gridColor = cssVar("--chart-grid", "#ececf0");

    for (let i = 0; i < coreCount; i++) {
      const valEl = document.getElementById(`core-val-${i}`);
      const canvas = document.getElementById(`core-canvas-${i}`);
      const pts = stream.slice(-40).map((s) => (Array.isArray(s.cores) && s.cores[i] !== undefined ? s.cores[i] : s.cpu));
      const latestVal = pts.length ? pts[pts.length - 1] : 0;
      if (valEl) valEl.textContent = `${Number(latestVal).toFixed(1)}%`;

      const info = prepCanvas(canvas, 220, 108);
      if (!info) continue;
      const { ctx, w, h } = info;
      ctx.clearRect(0, 0, w, h);

      ctx.strokeStyle = gridColor;
      ctx.lineWidth = 1;
      for (let r = 1; r < 4; r++) {
        const y = Math.round((h / 4) * r) + 0.5;
        ctx.beginPath();
        ctx.moveTo(0, y);
        ctx.lineTo(w, y);
        ctx.stroke();
      }
      for (let c = 1; c < 6; c++) {
        const x = Math.round((w / 6) * c) + 0.5;
        ctx.beginPath();
        ctx.moveTo(x, 0);
        ctx.lineTo(x, h);
        ctx.stroke();
      }

      if (pts.length > 1) {
        const xAt = (idx) => (idx / (pts.length - 1)) * w;
        const yAt = (v) => h - 2 - (Math.min(100, Math.max(0, v)) / 100) * (h - 4);
        ctx.beginPath();
        ctx.moveTo(xAt(0), h);
        pts.forEach((v, idx) => ctx.lineTo(xAt(idx), yAt(v)));
        ctx.lineTo(xAt(pts.length - 1), h);
        ctx.closePath();
        ctx.fillStyle = fill;
        ctx.fill();

        ctx.strokeStyle = stroke;
        ctx.lineWidth = 1.6;
        ctx.lineJoin = "round";
        ctx.beginPath();
        pts.forEach((v, idx) => {
          if (idx === 0) ctx.moveTo(xAt(idx), yAt(v));
          else ctx.lineTo(xAt(idx), yAt(v));
        });
        ctx.stroke();
      }
    }
  }

  function updateStageMetadata() {
    if (!latestMetrics || !latestDb) return;
    const m = latestMetrics;
    const h = m.host;
    const db = latestDb;
    const authed = Boolean(db.db_authenticated ?? db.mysql_authenticated);
    const nodeTag = activeNode === "vm" ? `VM (${h.hostname})` : `WSL2 (${h.hostname})`;

    if (viewMode === "cores") {
      els.stageHeading.textContent = `Logical Processors (${h.cpu_cores})`;
      els.stageSubtitle.textContent = `${nodeTag} · ${h.distro} · Overall ${m.cpu_percent.toFixed(1)}%`;
      const cls = m.cpu_percent >= latestRules.cpu_warn ? "warn" : "online";
      els.stageStatusBadge.className = `status-badge ${cls}`;
      els.stageStatusBadge.textContent = cls === "warn" ? "Elevated" : "Normal";
      return;
    }

    if (viewMode === "grid") {
      els.stageHeading.textContent = `All Live Graphs — ${nodeTag}`;
      els.stageSubtitle.textContent = `CPU, Memory, Network, and VM SQLite RPC (${RANGE_LABELS[chartWindow] || chartWindow})`;
      els.stageStatusBadge.className = `status-badge ${authed ? "online" : "warn"}`;
      els.stageStatusBadge.textContent = authed ? "Live · Connected" : "Live · Buffering";
      return;
    }

    const cfg = metricConfig(activeMetric);
    els.stageHeading.textContent = `${cfg.title} — ${nodeTag}`;
    els.mainGraphMetricLabel.textContent = cfg.axisLabel;

    if (activeMetric === "cpu") {
      els.stageSubtitle.textContent = `${h.cpu_cores} logical cores · ${h.distro}`;
      const cls = m.cpu_percent >= latestRules.cpu_crit ? "offline" : m.cpu_percent >= latestRules.cpu_warn ? "warn" : "online";
      els.stageStatusBadge.className = `status-badge ${cls}`;
      els.stageStatusBadge.textContent = cls === "offline" ? "Critical" : cls === "warn" ? "Elevated" : "Normal";
      els.specLabel1.textContent = "Utilization";
      els.specVal1.textContent = `${m.cpu_percent.toFixed(1)}%`;
      els.specLabel2.textContent = "Load avg (1 / 5 / 15m)";
      els.specVal2.textContent = h.load_avg.join(" / ");
      els.specLabel3.textContent = "Logical cores";
      els.specVal3.textContent = `${h.cpu_cores} cores`;
      els.specLabel4.textContent = "Uptime";
      els.specVal4.textContent = formatUptime(h.uptime_seconds);
    } else if (activeMetric === "mem") {
      els.stageSubtitle.textContent = `${m.memory.total_mb} MB total RAM · ${m.memory.swap_total_mb} MB swap`;
      const cls = m.memory.percent >= latestRules.mem_crit ? "offline" : m.memory.percent >= latestRules.mem_warn ? "warn" : "online";
      els.stageStatusBadge.className = `status-badge ${cls}`;
      els.stageStatusBadge.textContent = cls === "offline" ? "Critical" : cls === "warn" ? "Elevated" : "Healthy";
      els.specLabel1.textContent = "In use";
      els.specVal1.textContent = `${m.memory.percent.toFixed(1)}%`;
      els.specLabel2.textContent = "Used / Total";
      els.specVal2.textContent = `${m.memory.used_mb} / ${m.memory.total_mb} MB`;
      els.specLabel3.textContent = "Available";
      els.specVal3.textContent = `${m.memory.available_mb} MB`;
      els.specLabel4.textContent = "Swap used";
      els.specVal4.textContent = `${m.memory.swap_used_mb} / ${m.memory.swap_total_mb} MB`;
    } else if (activeMetric === "disk") {
      els.stageSubtitle.textContent = `Root filesystem (${m.disk.mount}) · ${m.disk.total_gb} GB capacity`;
      const cls = m.disk.percent >= latestRules.disk_crit ? "offline" : m.disk.percent >= latestRules.disk_warn ? "warn" : "online";
      els.stageStatusBadge.className = `status-badge ${cls}`;
      els.stageStatusBadge.textContent = cls === "offline" ? "Critical" : cls === "warn" ? "Filling up" : "Healthy";
      els.specLabel1.textContent = "Capacity used";
      els.specVal1.textContent = `${m.disk.percent.toFixed(1)}%`;
      els.specLabel2.textContent = "Used / Total";
      els.specVal2.textContent = `${m.disk.used_gb} / ${m.disk.total_gb} GB`;
      els.specLabel3.textContent = "Free space";
      els.specVal3.textContent = `${m.disk.free_gb} GB`;
      els.specLabel4.textContent = "Warn / Crit";
      els.specVal4.textContent = `${latestRules.disk_warn}% / ${latestRules.disk_crit}%`;
    } else if (activeMetric === "net") {
      els.stageSubtitle.textContent = `IP ${h.wsl_ip} to gateway ${h.windows_host_gateway}`;
      els.stageStatusBadge.className = "status-badge online";
      els.stageStatusBadge.textContent = "Active";
      const totalRate = (m.network.rx_rate_kbps + m.network.tx_rate_kbps).toFixed(1);
      els.specLabel1.textContent = "Combined rate";
      els.specVal1.textContent = `${totalRate} KB/s`;
      els.specLabel2.textContent = "Receive (RX)";
      els.specVal2.textContent = `${m.network.rx_rate_kbps} KB/s`;
      els.specLabel3.textContent = "Transmit (TX)";
      els.specVal3.textContent = `${m.network.tx_rate_kbps} KB/s`;
      els.specLabel4.textContent = "Total RX / TX";
      els.specVal4.textContent = `${m.network.rx_total_mb} / ${m.network.tx_total_mb} MB`;
    } else {
      els.stageSubtitle.textContent = `${db.host}:${db.port} · database '${db.database}'`;
      els.stageStatusBadge.className = `status-badge ${authed ? "online" : "warn"}`;
      els.stageStatusBadge.textContent = authed ? "Connected" : "Buffering";
      els.specLabel1.textContent = "RPC ping";
      els.specVal1.textContent = `${Number(db.latency_ms || 0).toFixed(1)} ms`;
      els.specLabel2.textContent = "TCP port";
      els.specVal2.textContent = db.tcp_reachable ? `Port ${db.port} open` : `Port ${db.port} closed`;
      els.specLabel3.textContent = "Stored snapshots";
      els.specVal3.textContent = String(db.stored_snapshots);
      els.specLabel4.textContent = "DB file size";
      els.specVal4.textContent = `${Number(db.db_size_kb || 0).toFixed(1)} KB`;
    }
  }

  function drawMainStage() {
    drawSparkline(els.sparkCpu, "cpu");
    drawSparkline(els.sparkMem, "mem");
    drawSparkline(els.sparkDisk, "disk");
    drawSparkline(els.sparkNet, "net");
    drawSparkline(els.sparkDb, "db");

    if (viewMode === "focused") {
      const cfg = metricConfig(activeMetric);
      const res = drawTaskManagerGraph(els.perfMainChart, activeMetric, {
        compact: false,
        hoverIndex: mainHoveredIndex,
      });
      if (res) {
        els.mainGraphScale.textContent = `Scale ${res.maxVal}${cfg.unit}`;
        if (res.data.length > 0) {
          const vals = res.data.map((d) => d.v);
          const avg = vals.reduce((a, b) => a + b, 0) / vals.length;
          const peak = Math.max(...vals);
          els.mainGraphMinMax.textContent = `Avg ${avg.toFixed(1)}${cfg.unit} · Peak ${peak.toFixed(1)}${cfg.unit}`;
          els.mainGraphTimeStart.textContent = shortTime(res.data[0].ts);
          els.mainGraphTimeEnd.textContent = shortTime(res.data[res.data.length - 1].ts);
        } else {
          els.mainGraphMinMax.textContent = "Avg -- · Peak --";
          els.mainGraphTimeStart.textContent = "--";
          els.mainGraphTimeEnd.textContent = "Now";
        }
      }
    } else if (viewMode === "cores") {
      drawLogicalCoresGrid();
    } else {
      drawTaskManagerGraph(els.gridChartCpu, "cpu", { compact: true });
      drawTaskManagerGraph(els.gridChartMem, "mem", { compact: true });
      drawTaskManagerGraph(els.gridChartNet, "net", { compact: true });
      drawTaskManagerGraph(els.gridChartDb, "db", { compact: true });
    }
  }

  if (els.perfMainChart) {
    els.perfMainChart.addEventListener("mousemove", (e) => {
      const data = getSeriesData(activeMetric);
      if (data.length === 0) return;
      const rect = els.perfMainChart.getBoundingClientRect();
      const padL = 44;
      const padR = 10;
      const plotW = Math.max(1, rect.width - padL - padR);
      const ratio = Math.max(0, Math.min(1, (e.clientX - rect.left - padL) / plotW));
      const idx = data.length === 1 ? 0 : Math.round(ratio * (data.length - 1));
      if (idx !== mainHoveredIndex) {
        mainHoveredIndex = idx;
        const pt = data[idx];
        const cfg = metricConfig(activeMetric);
        if (activeMetric === "net") {
          els.mainGraphHoverHint.textContent = `${shortTime(pt.ts)} — RX ${pt.v.toFixed(1)} KB/s, TX ${(pt.v2 || 0).toFixed(1)} KB/s`;
        } else {
          els.mainGraphHoverHint.textContent = `${shortTime(pt.ts)} — ${cfg.title} ${pt.v.toFixed(1)}${cfg.unit}`;
        }
        drawMainStage();
      }
    });

    els.perfMainChart.addEventListener("mouseleave", () => {
      if (mainHoveredIndex !== null) {
        mainHoveredIndex = null;
        els.mainGraphHoverHint.textContent = "Hover graph to inspect sample";
        drawMainStage();
      }
    });
  }

  function drawServicesLatencyChart() {
    const info = prepCanvas(els.servicesLatencyChart, 680, 140);
    if (!info) return;
    const { ctx, w, h } = info;
    ctx.clearRect(0, 0, w, h);

    const mutedColor = cssVar("--text-muted", "#63636b");
    const primaryColor = cssVar("--text-primary", "#09090b");
    const gridColor = cssVar("--chart-grid", "#ececf0");
    const okColor = cssVar("--series-cpu", "#0055ff");
    const errColor = cssVar("--status-err", "#b91c1c");
    const trackColor = cssVar("--bg-hover", "#f4f4f5");

    if (!latestServices.length) {
      ctx.fillStyle = mutedColor;
      ctx.font = '12.5px "Plus Jakarta Sans", sans-serif';
      ctx.textAlign = "center";
      ctx.fillText("No TCP endpoints configured.", w / 2, h / 2);
      ctx.textAlign = "left";
      return;
    }

    const items = latestServices.slice(0, 5);
    const padL = 165;
    const padR = 78;
    const padT = 14;
    const padB = 14;
    const rowH = (h - padT - padB) / items.length;
    const barMaxW = Math.max(40, w - padL - padR);
    const maxMs = niceCeiling(Math.max(...items.map((s) => Number(s.latency_ms || 0)), 1), 5);

    ctx.strokeStyle = gridColor;
    ctx.lineWidth = 1;
    for (let i = 0; i <= 4; i++) {
      const gx = Math.round(padL + (barMaxW / 4) * i) + 0.5;
      ctx.beginPath();
      ctx.moveTo(gx, padT - 4);
      ctx.lineTo(gx, h - padB + 4);
      ctx.stroke();
    }

    items.forEach((svc, idx) => {
      const cy = padT + idx * rowH + rowH / 2;
      const barH = Math.min(14, Math.max(8, rowH * 0.48));
      const y = cy - barH / 2;

      ctx.fillStyle = primaryColor;
      ctx.font = '12px "Plus Jakarta Sans", sans-serif';
      ctx.textAlign = "right";
      const name = svc.service_name.length > 22 ? svc.service_name.slice(0, 21) + "…" : svc.service_name;
      ctx.fillText(name, padL - 12, cy + 4);

      ctx.fillStyle = trackColor;
      ctx.fillRect(padL, y, barMaxW, barH);

      if (svc.status === "ONLINE" && svc.latency_ms !== null && svc.latency_ms !== undefined) {
        const bw = Math.max(4, (Number(svc.latency_ms) / maxMs) * barMaxW);
        ctx.fillStyle = okColor;
        ctx.fillRect(padL, y, bw, barH);
        ctx.fillStyle = primaryColor;
        ctx.font = '11.5px "IBM Plex Mono", monospace';
        ctx.textAlign = "left";
        ctx.fillText(`${svc.latency_ms} ms`, padL + barMaxW + 10, cy + 4);
      } else if (svc.status === "OFFLINE") {
        ctx.fillStyle = errColor;
        ctx.fillRect(padL, y, 6, barH);
        ctx.font = '11.5px "IBM Plex Mono", monospace';
        ctx.textAlign = "left";
        ctx.fillText("Timeout", padL + barMaxW + 10, cy + 4);
      } else {
        ctx.fillStyle = mutedColor;
        ctx.font = '11.5px "IBM Plex Mono", monospace';
        ctx.textAlign = "left";
        ctx.fillText("Pending", padL + barMaxW + 10, cy + 4);
      }
    });
    ctx.textAlign = "left";
  }

  function drawHistoryTrendChart() {
    const info = prepCanvas(els.historyTrendChart, 1020, 220);
    if (!info) return;
    const { ctx, w, h } = info;
    ctx.clearRect(0, 0, w, h);

    const gridColor = cssVar("--chart-grid", "#ececf0");
    const axisColor = cssVar("--chart-axis", "#d4d4d8");
    const mutedColor = cssVar("--text-muted", "#63636b");
    const canvasBg = cssVar("--bg-canvas", "#ffffff");
    const cpuCol = cssVar("--series-cpu", "#0055ff");
    const cpuFill = cssVar("--series-cpu-fill", "rgba(0,85,255,0.10)");
    const memCol = cssVar("--series-mem", "#0f766e");
    const diskCol = cssVar("--series-disk", "#18181b");

    const padL = 44;
    const padR = 14;
    const padT = 12;
    const padB = 26;
    const plotW = w - padL - padR;
    const plotH = h - padT - padB;

    ctx.strokeStyle = gridColor;
    ctx.lineWidth = 1;
    ctx.fillStyle = mutedColor;
    ctx.font = '10.5px "IBM Plex Mono", monospace';
    ctx.textAlign = "right";
    [0, 25, 50, 75, 100].forEach((val) => {
      const y = Math.round(padT + plotH - (val / 100) * plotH) + 0.5;
      ctx.beginPath();
      ctx.moveTo(padL, y);
      ctx.lineTo(w - padR, y);
      ctx.stroke();
      ctx.fillText(`${val}%`, padL - 7, y + 3.5);
    });
    for (let c = 0; c <= 10; c++) {
      const x = Math.round(padL + (plotW / 10) * c) + 0.5;
      ctx.beginPath();
      ctx.moveTo(x, padT);
      ctx.lineTo(x, padT + plotH);
      ctx.stroke();
    }
    ctx.textAlign = "left";

    const series = [...latestSnapshots].reverse();
    if (series.length === 0) {
      ctx.fillStyle = mutedColor;
      ctx.font = '12.5px "Plus Jakarta Sans", sans-serif';
      ctx.textAlign = "center";
      ctx.fillText(`No saved snapshots in the ${RANGE_LABELS[historyRange] || historyRange}.`, padL + plotW / 2, padT + plotH / 2);
      ctx.textAlign = "left";
      return;
    }

    const xAt = (idx) => (series.length === 1 ? padL + plotW / 2 : padL + (idx / (series.length - 1)) * plotW);
    const yAt = (val) => padT + plotH - (Math.min(100, Math.max(0, Number(val || 0))) / 100) * plotH;

    const drawLine = (key, color, dash, fill) => {
      if (series.length === 1) {
        ctx.fillStyle = color;
        ctx.beginPath();
        ctx.arc(xAt(0), yAt(series[0][key]), 4, 0, Math.PI * 2);
        ctx.fill();
        return;
      }
      if (fill) {
        const grad = ctx.createLinearGradient(0, padT, 0, padT + plotH);
        grad.addColorStop(0, fill);
        grad.addColorStop(1, "rgba(0,0,0,0)");
        ctx.beginPath();
        ctx.moveTo(xAt(0), padT + plotH);
        series.forEach((s, i) => ctx.lineTo(xAt(i), yAt(s[key])));
        ctx.lineTo(xAt(series.length - 1), padT + plotH);
        ctx.closePath();
        ctx.fillStyle = grad;
        ctx.fill();
      }
      ctx.save();
      ctx.strokeStyle = color;
      ctx.lineWidth = dash.length ? 1.7 : 2;
      ctx.lineJoin = "round";
      ctx.setLineDash(dash);
      ctx.beginPath();
      series.forEach((s, i) => {
        if (i === 0) ctx.moveTo(xAt(i), yAt(s[key]));
        else ctx.lineTo(xAt(i), yAt(s[key]));
      });
      ctx.stroke();
      ctx.restore();
    };

    drawLine("disk_percent", diskCol, [2, 3], null);
    drawLine("mem_percent", memCol, [5, 4], null);
    drawLine("cpu_percent", cpuCol, [], cpuFill);

    if (historyHoveredIndex !== null && historyHoveredIndex >= 0 && historyHoveredIndex < series.length) {
      const pt = series[historyHoveredIndex];
      const hx = Math.round(xAt(historyHoveredIndex)) + 0.5;
      ctx.save();
      ctx.strokeStyle = axisColor;
      ctx.lineWidth = 1;
      ctx.setLineDash([2, 3]);
      ctx.beginPath();
      ctx.moveTo(hx, padT);
      ctx.lineTo(hx, padT + plotH);
      ctx.stroke();
      ctx.restore();

      [
        { val: pt.cpu_percent, col: cpuCol },
        { val: pt.mem_percent, col: memCol },
        { val: pt.disk_percent, col: diskCol },
      ].forEach((dot) => {
        ctx.save();
        ctx.fillStyle = dot.col;
        ctx.strokeStyle = canvasBg;
        ctx.lineWidth = 2;
        ctx.beginPath();
        ctx.arc(hx, yAt(dot.val), 4, 0, Math.PI * 2);
        ctx.fill();
        ctx.stroke();
        ctx.restore();
      });
    }

    ctx.fillStyle = mutedColor;
    ctx.font = '10.5px "IBM Plex Mono", monospace';
    ctx.textAlign = "left";
    ctx.fillText(shortTime(series[0].recorded_at), padL, h - 7);
    if (series.length > 2) {
      const mid = series[Math.floor(series.length / 2)];
      ctx.textAlign = "center";
      ctx.fillText(shortTime(mid.recorded_at), padL + plotW / 2, h - 7);
    }
    if (series.length > 1) {
      ctx.textAlign = "right";
      ctx.fillText(shortTime(series[series.length - 1].recorded_at), w - padR, h - 7);
      ctx.textAlign = "left";
    }
  }

  if (els.historyTrendChart) {
    els.historyTrendChart.addEventListener("mousemove", (e) => {
      const series = [...latestSnapshots].reverse();
      if (!series.length) return;
      const rect = els.historyTrendChart.getBoundingClientRect();
      const padL = 44;
      const padR = 14;
      const plotW = Math.max(1, rect.width - padL - padR);
      const ratio = Math.max(0, Math.min(1, (e.clientX - rect.left - padL) / plotW));
      const idx = series.length === 1 ? 0 : Math.round(ratio * (series.length - 1));
      if (idx !== historyHoveredIndex) {
        historyHoveredIndex = idx;
        const pt = series[idx];
        els.historyHoverReadout.textContent = `${pt.recorded_at} — CPU ${Number(pt.cpu_percent).toFixed(1)}%, RAM ${Number(pt.mem_percent).toFixed(1)}%, Disk ${Number(pt.disk_percent).toFixed(1)}%`;
        drawHistoryTrendChart();
      }
    });
    els.historyTrendChart.addEventListener("mouseleave", () => {
      if (historyHoveredIndex !== null) {
        historyHoveredIndex = null;
        els.historyHoverReadout.textContent = "Stored CPU, RAM, and Disk readings from VirtualBox VM SQLite";
        drawHistoryTrendChart();
      }
    });
  }

  // ---- ANALYTICS GRAPHS & ENGINE ----
  function formatDurationShort(sec) {
    if (sec === null || sec === undefined) return "--";
    const s = Math.round(Number(sec));
    if (s < 60) return `${s}s`;
    const m = Math.floor(s / 60);
    if (m < 60) return `${m}m ${s % 60}s`;
    return `${Math.floor(m / 60)}h ${m % 60}m`;
  }

  function drawAnalyticsAnomalyChart() {
    const info = prepCanvas(els.anAnomalyChart, 1020, 250);
    if (!info) return;
    const { ctx, w, h } = info;
    ctx.clearRect(0, 0, w, h);

    const gridColor = cssVar("--chart-grid", "#ececf0");
    const axisColor = cssVar("--chart-axis", "#d4d4d8");
    const mutedColor = cssVar("--text-muted", "#63636b");
    const canvasBg = cssVar("--bg-canvas", "#ffffff");
    const cpuCol = cssVar("--series-cpu", "#0055ff");
    const cpuBand = cssVar("--series-cpu-fill", "rgba(0,85,255,0.12)");
    const memCol = cssVar("--series-mem", "#0f766e");
    const warnCol = cssVar("--status-warn", "#92400e");
    const anomCol = cssVar("--series-threshold", "#dc2626");

    const padL = 44;
    const padR = 16;
    const padT = 14;
    const padB = 26;
    const plotW = w - padL - padR;
    const plotH = h - padT - padB;

    // Grid
    ctx.strokeStyle = gridColor;
    ctx.lineWidth = 1;
    ctx.fillStyle = mutedColor;
    ctx.font = '10.5px "IBM Plex Mono", monospace';
    ctx.textAlign = "right";
    [0, 25, 50, 75, 100].forEach((val) => {
      const y = Math.round(padT + plotH - (val / 100) * plotH) + 0.5;
      ctx.beginPath();
      ctx.moveTo(padL, y);
      ctx.lineTo(w - padR, y);
      ctx.stroke();
      ctx.fillText(`${val}%`, padL - 7, y + 3.5);
    });
    for (let c = 0; c <= 10; c++) {
      const x = Math.round(padL + (plotW / 10) * c) + 0.5;
      ctx.beginPath();
      ctx.moveTo(x, padT);
      ctx.lineTo(x, padT + plotH);
      ctx.stroke();
    }
    ctx.textAlign = "left";

    const tl = (latestAnalytics && latestAnalytics.timeline) || [];
    const rules = (latestAnalytics && latestAnalytics.rules) || latestRules;

    // CPU warn threshold reference line
    if (rules.cpu_warn > 0 && rules.cpu_warn <= 100) {
      const ty = Math.round(padT + plotH - (rules.cpu_warn / 100) * plotH) + 0.5;
      ctx.save();
      ctx.strokeStyle = warnCol;
      ctx.lineWidth = 1;
      ctx.setLineDash([4, 4]);
      ctx.beginPath();
      ctx.moveTo(padL, ty);
      ctx.lineTo(w - padR, ty);
      ctx.stroke();
      ctx.fillStyle = warnCol;
      ctx.font = '10px "IBM Plex Mono", monospace';
      ctx.textAlign = "right";
      ctx.fillText(`CPU warn ${rules.cpu_warn}%`, w - padR - 4, ty - 3);
      ctx.restore();
    }

    if (!tl.length) {
      ctx.fillStyle = mutedColor;
      ctx.font = '12.5px "Plus Jakarta Sans", sans-serif';
      ctx.textAlign = "center";
      ctx.fillText("Not enough stored snapshots in this window yet.", padL + plotW / 2, padT + plotH / 2);
      ctx.textAlign = "left";
      return;
    }

    const xAt = (idx) => (tl.length === 1 ? padL + plotW / 2 : padL + (idx / (tl.length - 1)) * plotW);
    const yAt = (v) => padT + plotH - (Math.min(100, Math.max(0, Number(v || 0))) / 100) * plotH;

    // CPU avg-to-max peak envelope band
    if (tl.length > 1) {
      ctx.beginPath();
      tl.forEach((pt, i) => {
        if (i === 0) ctx.moveTo(xAt(i), yAt(pt.max_cpu));
        else ctx.lineTo(xAt(i), yAt(pt.max_cpu));
      });
      for (let i = tl.length - 1; i >= 0; i--) {
        ctx.lineTo(xAt(i), yAt(tl[i].avg_cpu));
      }
      ctx.closePath();
      ctx.fillStyle = cpuBand;
      ctx.fill();

      // RAM avg (dashed)
      ctx.save();
      ctx.strokeStyle = memCol;
      ctx.lineWidth = 1.75;
      ctx.setLineDash([5, 4]);
      ctx.lineJoin = "round";
      ctx.beginPath();
      tl.forEach((pt, i) => {
        if (i === 0) ctx.moveTo(xAt(i), yAt(pt.avg_mem));
        else ctx.lineTo(xAt(i), yAt(pt.avg_mem));
      });
      ctx.stroke();
      ctx.restore();

      // CPU avg (solid)
      ctx.save();
      ctx.strokeStyle = cpuCol;
      ctx.lineWidth = 2;
      ctx.lineJoin = "round";
      ctx.beginPath();
      tl.forEach((pt, i) => {
        if (i === 0) ctx.moveTo(xAt(i), yAt(pt.avg_cpu));
        else ctx.lineTo(xAt(i), yAt(pt.avg_cpu));
      });
      ctx.stroke();
      ctx.restore();
    }

    // Anomaly diamond markers
    tl.forEach((pt, i) => {
      if (!pt.has_anomaly) return;
      const ax = xAt(i);
      const ay = yAt(pt.max_cpu);
      ctx.save();
      ctx.translate(ax, ay);
      ctx.rotate(Math.PI / 4);
      ctx.fillStyle = anomCol;
      ctx.strokeStyle = canvasBg;
      ctx.lineWidth = 1.5;
      ctx.fillRect(-4.5, -4.5, 9, 9);
      ctx.strokeRect(-4.5, -4.5, 9, 9);
      ctx.restore();
    });

    // Hover crosshair
    if (analyticsHoverIndex !== null && analyticsHoverIndex >= 0 && analyticsHoverIndex < tl.length) {
      const pt = tl[analyticsHoverIndex];
      const hx = Math.round(xAt(analyticsHoverIndex)) + 0.5;
      ctx.save();
      ctx.strokeStyle = axisColor;
      ctx.lineWidth = 1;
      ctx.setLineDash([2, 3]);
      ctx.beginPath();
      ctx.moveTo(hx, padT);
      ctx.lineTo(hx, padT + plotH);
      ctx.stroke();
      ctx.restore();

      [
        { v: pt.avg_cpu, col: cpuCol },
        { v: pt.avg_mem, col: memCol },
      ].forEach((dot) => {
        ctx.save();
        ctx.fillStyle = dot.col;
        ctx.strokeStyle = canvasBg;
        ctx.lineWidth = 2;
        ctx.beginPath();
        ctx.arc(hx, yAt(dot.v), 4.5, 0, Math.PI * 2);
        ctx.fill();
        ctx.stroke();
        ctx.restore();
      });
    }

    // X-axis ticks
    ctx.fillStyle = mutedColor;
    ctx.font = '10.5px "IBM Plex Mono", monospace';
    ctx.textAlign = "left";
    ctx.fillText(shortTime(tl[0].ts), padL, h - 7);
    if (tl.length > 2) {
      ctx.textAlign = "center";
      ctx.fillText(shortTime(tl[Math.floor(tl.length / 2)].ts), padL + plotW / 2, h - 7);
    }
    if (tl.length > 1) {
      ctx.textAlign = "right";
      ctx.fillText(shortTime(tl[tl.length - 1].ts), w - padR, h - 7);
      ctx.textAlign = "left";
    }
  }

  if (els.anAnomalyChart) {
    els.anAnomalyChart.addEventListener("mousemove", (e) => {
      const tl = (latestAnalytics && latestAnalytics.timeline) || [];
      if (!tl.length) return;
      const rect = els.anAnomalyChart.getBoundingClientRect();
      const padL = 44;
      const padR = 16;
      const plotW = Math.max(1, rect.width - padL - padR);
      const ratio = Math.max(0, Math.min(1, (e.clientX - rect.left - padL) / plotW));
      const idx = tl.length === 1 ? 0 : Math.round(ratio * (tl.length - 1));
      if (idx !== analyticsHoverIndex) {
        analyticsHoverIndex = idx;
        const pt = tl[idx];
        els.anTrendHover.textContent = `${pt.ts} (${pt.samples} samples) — CPU avg ${pt.avg_cpu}% / peak ${pt.max_cpu}% · RAM avg ${pt.avg_mem}%${pt.has_anomaly ? " · ANOMALY" : ""}`;
        drawAnalyticsAnomalyChart();
      }
    });
    els.anAnomalyChart.addEventListener("mouseleave", () => {
      if (analyticsHoverIndex !== null) {
        analyticsHoverIndex = null;
        els.anTrendHover.textContent = "CPU avg & peak band, RAM avg, alert threshold, and statistical spikes (> μ + 2σ)";
        drawAnalyticsAnomalyChart();
      }
    });
  }

  function drawAnalyticsPercentileChart() {
    const info = prepCanvas(els.anPercentileChart, 520, 215);
    if (!info) return;
    const { ctx, w, h } = info;
    ctx.clearRect(0, 0, w, h);

    const gridColor = cssVar("--chart-grid", "#ececf0");
    const mutedColor = cssVar("--text-muted", "#63636b");
    const primaryColor = cssVar("--text-primary", "#09090b");
    const p50Col = cssVar("--border-strong", "#a1a1aa");
    const p95Col = cssVar("--series-cpu", "#0055ff");
    const maxCol = cssVar("--series-disk", "#18181b");

    const pct = latestAnalytics && latestAnalytics.percentiles;
    if (!pct || !latestAnalytics.sample_count) {
      ctx.fillStyle = mutedColor;
      ctx.font = '12.5px "Plus Jakarta Sans", sans-serif';
      ctx.textAlign = "center";
      ctx.fillText("No samples available for percentile breakdown.", w / 2, h / 2);
      ctx.textAlign = "left";
      return;
    }

    const groups = [
      { label: "CPU", vals: [pct.cpu.p50, pct.cpu.p95, pct.cpu.max] },
      { label: "Memory", vals: [pct.mem.p50, pct.mem.p95, pct.mem.max] },
      { label: "Disk", vals: [pct.disk.p50, pct.disk.p95, pct.disk.max] },
    ];
    const colors = [p50Col, p95Col, maxCol];
    const padL = 40;
    const padR = 14;
    const padT = 26;
    const padB = 30;
    const plotW = w - padL - padR;
    const plotH = h - padT - padB;

    ctx.strokeStyle = gridColor;
    ctx.lineWidth = 1;
    ctx.fillStyle = mutedColor;
    ctx.font = '10.5px "IBM Plex Mono", monospace';
    ctx.textAlign = "right";
    [0, 25, 50, 75, 100].forEach((val) => {
      const y = Math.round(padT + plotH - (val / 100) * plotH) + 0.5;
      ctx.beginPath();
      ctx.moveTo(padL, y);
      ctx.lineTo(w - padR, y);
      ctx.stroke();
      ctx.fillText(`${val}%`, padL - 6, y + 3.5);
    });

    const groupW = plotW / groups.length;
    const barW = Math.min(34, Math.max(14, (groupW - 32) / 3));
    const barGap = 5;

    groups.forEach((g, gi) => {
      const cx = padL + gi * groupW + groupW / 2;
      const totalW = barW * 3 + barGap * 2;
      const startX = cx - totalW / 2;

      g.vals.forEach((val, bi) => {
        const clamped = Math.min(100, Math.max(0, Number(val || 0)));
        const bh = Math.max(2, (clamped / 100) * plotH);
        const bx = startX + bi * (barW + barGap);
        const by = padT + plotH - bh;
        ctx.fillStyle = colors[bi];
        ctx.fillRect(bx, by, barW, bh);

        ctx.fillStyle = primaryColor;
        ctx.font = '10px "IBM Plex Mono", monospace';
        ctx.textAlign = "center";
        ctx.fillText(`${clamped.toFixed(0)}%`, bx + barW / 2, by - 4);
      });

      ctx.fillStyle = mutedColor;
      ctx.font = '12px "Plus Jakarta Sans", sans-serif';
      ctx.textAlign = "center";
      ctx.fillText(g.label, cx, h - 9);
    });
    ctx.textAlign = "left";
  }

  function drawAnalyticsHostChart() {
    const info = prepCanvas(els.anHostChart, 520, 215);
    if (!info) return;
    const { ctx, w, h } = info;
    ctx.clearRect(0, 0, w, h);

    const gridColor = cssVar("--chart-grid", "#ececf0");
    const mutedColor = cssVar("--text-muted", "#63636b");
    const primaryColor = cssVar("--text-primary", "#09090b");
    const palette = [
      cssVar("--series-cpu", "#0055ff"),
      cssVar("--series-mem", "#0f766e"),
      cssVar("--series-disk", "#18181b"),
      cssVar("--series-net-rx", "#0284c7"),
    ];

    const hosts = (latestAnalytics && latestAnalytics.host_comparison) || [];
    if (els.anHostLegend) {
      els.anHostLegend.innerHTML = hosts
        .slice(0, 4)
        .map(
          (hc, i) =>
            `<span class="legend-item"><span class="legend-swatch" style="background:${palette[i % palette.length]}"></span>${esc(hc.hostname)} (${hc.samples})</span>`
        )
        .join("");
    }

    if (!hosts.length) {
      ctx.fillStyle = mutedColor;
      ctx.font = '12.5px "Plus Jakarta Sans", sans-serif';
      ctx.textAlign = "center";
      ctx.fillText("No host snapshots recorded yet.", w / 2, h / 2);
      ctx.textAlign = "left";
      return;
    }

    const metrics = [
      { label: "Avg CPU", key: "avg_cpu" },
      { label: "P95 CPU", key: "p95_cpu" },
      { label: "Avg RAM", key: "avg_mem" },
      { label: "Disk", key: "avg_disk" },
    ];
    const shownHosts = hosts.slice(0, 4);
    const padL = 40;
    const padR = 14;
    const padT = 26;
    const padB = 30;
    const plotW = w - padL - padR;
    const plotH = h - padT - padB;

    ctx.strokeStyle = gridColor;
    ctx.lineWidth = 1;
    ctx.fillStyle = mutedColor;
    ctx.font = '10.5px "IBM Plex Mono", monospace';
    ctx.textAlign = "right";
    [0, 25, 50, 75, 100].forEach((val) => {
      const y = Math.round(padT + plotH - (val / 100) * plotH) + 0.5;
      ctx.beginPath();
      ctx.moveTo(padL, y);
      ctx.lineTo(w - padR, y);
      ctx.stroke();
      ctx.fillText(`${val}%`, padL - 6, y + 3.5);
    });

    const groupW = plotW / metrics.length;
    const barGap = 4;
    const barW = Math.min(28, Math.max(10, (groupW - 24 - barGap * (shownHosts.length - 1)) / shownHosts.length));

    metrics.forEach((met, mi) => {
      const cx = padL + mi * groupW + groupW / 2;
      const totalW = barW * shownHosts.length + barGap * (shownHosts.length - 1);
      const startX = cx - totalW / 2;

      shownHosts.forEach((hc, hi) => {
        const val = Math.min(100, Math.max(0, Number(hc[met.key] || 0)));
        const bh = Math.max(2, (val / 100) * plotH);
        const bx = startX + hi * (barW + barGap);
        const by = padT + plotH - bh;
        ctx.fillStyle = palette[hi % palette.length];
        ctx.fillRect(bx, by, barW, bh);

        ctx.fillStyle = primaryColor;
        ctx.font = '9.5px "IBM Plex Mono", monospace';
        ctx.textAlign = "center";
        ctx.fillText(`${val.toFixed(0)}%`, bx + barW / 2, by - 4);
      });

      ctx.fillStyle = mutedColor;
      ctx.font = '11.5px "Plus Jakarta Sans", sans-serif';
      ctx.textAlign = "center";
      ctx.fillText(met.label, cx, h - 9);
    });
    ctx.textAlign = "left";
  }

  function drawAnalyticsDistChart() {
    const info = prepCanvas(els.anDistChart, 520, 215);
    if (!info) return;
    const { ctx, w, h } = info;
    ctx.clearRect(0, 0, w, h);

    const gridColor = cssVar("--chart-grid", "#ececf0");
    const mutedColor = cssVar("--text-muted", "#63636b");
    const primaryColor = cssVar("--text-primary", "#09090b");
    const cpuCol = cssVar("--series-cpu", "#0055ff");
    const memCol = cssVar("--series-mem", "#0f766e");

    const dist = latestAnalytics && latestAnalytics.distribution;
    if (!dist || !latestAnalytics.sample_count) {
      ctx.fillStyle = mutedColor;
      ctx.font = '12.5px "Plus Jakarta Sans", sans-serif';
      ctx.textAlign = "center";
      ctx.fillText("No samples available for histogram.", w / 2, h / 2);
      ctx.textAlign = "left";
      return;
    }

    const labels = dist.labels || [];
    const cCounts = dist.cpu_counts || [];
    const mCounts = dist.mem_counts || [];
    const maxCnt = Math.max(4, ...cCounts, ...mCounts);
    const ceilCnt = niceCeiling(maxCnt, 5);

    const padL = 36;
    const padR = 12;
    const padT = 20;
    const padB = 30;
    const plotW = w - padL - padR;
    const plotH = h - padT - padB;

    ctx.strokeStyle = gridColor;
    ctx.lineWidth = 1;
    ctx.fillStyle = mutedColor;
    ctx.font = '10.5px "IBM Plex Mono", monospace';
    ctx.textAlign = "right";
    for (let r = 0; r <= 4; r++) {
      const val = Math.round(ceilCnt * (1 - r / 4));
      const y = Math.round(padT + (plotH / 4) * r) + 0.5;
      ctx.beginPath();
      ctx.moveTo(padL, y);
      ctx.lineTo(w - padR, y);
      ctx.stroke();
      ctx.fillText(String(val), padL - 6, y + 3.5);
    }

    const groupW = plotW / Math.max(1, labels.length);
    const barGap = 3;
    const barW = Math.min(22, Math.max(8, (groupW - 14) / 2));

    labels.forEach((lbl, i) => {
      const cx = padL + i * groupW + groupW / 2;
      const startX = cx - (barW * 2 + barGap) / 2;
      [
        { cnt: cCounts[i] || 0, col: cpuCol },
        { cnt: mCounts[i] || 0, col: memCol },
      ].forEach((item, bi) => {
        const bh = item.cnt > 0 ? Math.max(2, (item.cnt / ceilCnt) * plotH) : 0;
        const bx = startX + bi * (barW + barGap);
        const by = padT + plotH - bh;
        if (bh > 0) {
          ctx.fillStyle = item.col;
          ctx.fillRect(bx, by, barW, bh);
          ctx.fillStyle = primaryColor;
          ctx.font = '9.5px "IBM Plex Mono", monospace';
          ctx.textAlign = "center";
          ctx.fillText(String(item.cnt), bx + barW / 2, by - 4);
        }
      });

      ctx.fillStyle = mutedColor;
      ctx.font = '10.5px "IBM Plex Mono", monospace';
      ctx.textAlign = "center";
      ctx.fillText(lbl, cx, h - 9);
    });
    ctx.textAlign = "left";
  }

  function drawAnalyticsForecastChart() {
    const info = prepCanvas(els.anForecastChart, 520, 215);
    if (!info) return;
    const { ctx, w, h } = info;
    ctx.clearRect(0, 0, w, h);

    const mutedColor = cssVar("--text-muted", "#63636b");
    const primaryColor = cssVar("--text-primary", "#09090b");
    const trackColor = cssVar("--bg-hover", "#f4f4f5");
    const gridColor = cssVar("--chart-grid", "#ececf0");
    const memCol = cssVar("--series-mem", "#0f766e");
    const diskCol = cssVar("--series-disk", "#18181b");
    const warnCol = cssVar("--status-warn", "#92400e");
    const critCol = cssVar("--series-threshold", "#dc2626");

    const fc = latestAnalytics && latestAnalytics.forecast;
    if (!fc) {
      ctx.fillStyle = mutedColor;
      ctx.font = '12.5px "Plus Jakarta Sans", sans-serif';
      ctx.textAlign = "center";
      ctx.fillText("Forecast data unavailable.", w / 2, h / 2);
      ctx.textAlign = "left";
      return;
    }

    const fcHostSuffix = fc.host && fc.host !== "all" ? ` · ${fc.host}` : "";
    const rows = [
      { title: `Memory (RAM)${fcHostSuffix}`, data: fc.mem, color: memCol },
      { title: `Disk Storage (/)${fcHostSuffix}`, data: fc.disk, color: diskCol },
    ];
    const padL = 18;
    const padR = 18;
    const barW = Math.max(80, w - padL - padR);
    const blockH = (h - 20) / 2;

    rows.forEach((row, idx) => {
      const d = row.data;
      const topY = 14 + idx * blockH;
      const barY = topY + 26;
      const barH = 18;

      // Header row
      ctx.fillStyle = primaryColor;
      ctx.font = '600 13px "Plus Jakarta Sans", sans-serif';
      ctx.textAlign = "left";
      ctx.fillText(row.title, padL, topY + 14);

      ctx.fillStyle = mutedColor;
      ctx.font = '11.5px "IBM Plex Mono", monospace';
      ctx.textAlign = "right";
      ctx.fillText(
        `Now ${d.current}% · +24h ${d.projected_24h}% · ${d.status}`,
        w - padR,
        topY + 14
      );

      // Scale ticks
      ctx.strokeStyle = gridColor;
      ctx.lineWidth = 1;
      [0, 25, 50, 75, 100].forEach((p) => {
        const gx = Math.round(padL + (p / 100) * barW) + 0.5;
        ctx.beginPath();
        ctx.moveTo(gx, barY - 2);
        ctx.lineTo(gx, barY + barH + 2);
        ctx.stroke();
      });

      // Track
      ctx.fillStyle = trackColor;
      ctx.fillRect(padL, barY, barW, barH);

      // Projected 24h delta extension (if growing)
      if (d.projected_24h > d.current) {
        const x1 = padL + (Math.min(100, d.current) / 100) * barW;
        const x2 = padL + (Math.min(100, d.projected_24h) / 100) * barW;
        ctx.fillStyle = "rgba(220, 38, 38, 0.22)";
        ctx.fillRect(x1, barY, Math.max(2, x2 - x1), barH);
      }

      // Current utilization fill
      const cw = Math.max(3, (Math.min(100, d.current) / 100) * barW);
      ctx.fillStyle = d.current >= d.warn_thr ? critCol : row.color;
      ctx.fillRect(padL, barY, cw, barH);

      // Warning threshold vertical marker
      const wx = Math.round(padL + (Math.min(100, d.warn_thr) / 100) * barW) + 0.5;
      ctx.strokeStyle = warnCol;
      ctx.lineWidth = 2;
      ctx.beginPath();
      ctx.moveTo(wx, barY - 4);
      ctx.lineTo(wx, barY + barH + 4);
      ctx.stroke();

      // Subcaption
      ctx.fillStyle = mutedColor;
      ctx.font = '11px "IBM Plex Mono", monospace';
      ctx.textAlign = "left";
      ctx.fillText(
        `Headroom: ${d.headroom}% below warn (${d.warn_thr}%)`,
        padL,
        barY + barH + 18
      );
      ctx.textAlign = "right";
      const slopeSign = d.slope_per_hour >= 0 ? "+" : "";
      ctx.fillText(`Trend ${slopeSign}${d.slope_per_hour}% / hr`, w - padR, barY + barH + 18);
    });
    ctx.textAlign = "left";
  }

  function renderAnalytics(an) {
    latestAnalytics = an;
    if (!an) return;

    // Host filter dropdown sync
    const hostOptions = ["all", ...(an.hosts || [])];
    if (document.activeElement !== els.analyticsHostSelect) {
      els.analyticsHostSelect.innerHTML = hostOptions
        .map(
          (h) =>
            `<option value="${esc(h)}" ${h === analyticsHost ? "selected" : ""}>${h === "all" ? "All hosts" : esc(h)}</option>`
        )
        .join("");
    }

    els.analyticsSamplesBadge.textContent = `${an.sample_count} ${an.sample_count === 1 ? "sample" : "samples"}`;

    const hCls =
      an.health_score >= 90 ? "online" : an.health_score >= 75 ? "online" : an.health_score >= 50 ? "warn" : "offline";
    els.anHealthBadge.className = `status-badge ${hCls}`;
    els.anHealthBadge.textContent = an.health_label || "Healthy";
    els.anHealthScore.textContent = `${an.health_score} / 100`;
    els.anUptimeSub.textContent = `Service uptime ${Number(an.service_uptime_avg || 100).toFixed(1)}%`;

    const pct = an.percentiles || {};
    const cpu = pct.cpu || {};
    const mem = pct.mem || {};
    const fc = an.forecast || {};

    els.anCpuP95.textContent = `${Number(cpu.p95 || 0).toFixed(1)}%`;
    els.anCpuPeak.textContent = `Peak ${Number(cpu.max || 0).toFixed(1)}%`;
    els.anCpuSub.textContent = `Avg ${Number(cpu.avg || 0).toFixed(1)}% · σ ${Number(cpu.stddev || 0).toFixed(1)}%`;

    els.anMemP95.textContent = `${Number(mem.p95 || 0).toFixed(1)}%`;
    els.anMemPeak.textContent = `Peak ${Number(mem.max || 0).toFixed(1)}%`;
    els.anMemSub.textContent = `Avg ${Number(mem.avg || 0).toFixed(1)}% · Headroom ${fc.mem ? fc.mem.headroom : "--"}%`;

    const inc = an.incidents || {};
    const anomCnt = Number(an.anomaly_count || 0);
    els.anAnomaliesPill.textContent = `${anomCnt} ${anomCnt === 1 ? "spike" : "spikes"}`;
    els.anIncidentsTotal.textContent = `${inc.total || 0} ${inc.total === 1 ? "alert" : "alerts"}`;
    const mttrTxt = formatDurationShort(inc.mttr_seconds);
    els.anMttrSub.textContent = `MTTR ${mttrTxt} · ${inc.open || 0} open`;
    els.anIncMttrBadge.textContent = `MTTR ${mttrTxt}`;

    // Anomalies table
    const anoms = an.anomalies || [];
    els.anSpikesCount.textContent = `${anomCnt} detected`;
    if (!anoms.length) {
      els.anAnomaliesTbody.innerHTML = `<tr><td colspan="6" class="state-cell">No statistical spikes or threshold breaches detected in this window.</td></tr>`;
    } else {
      els.anAnomaliesTbody.innerHTML = anoms
        .map(
          (a) => `
        <tr>
          <td class="mono-value" title="${esc(a.recorded_at)}">${esc(shortTime(a.recorded_at))}</td>
          <td><strong>${esc(a.hostname)}</strong></td>
          <td>${esc(a.metric)}</td>
          <td class="mono-value num-col">${Number(a.value).toFixed(1)}%</td>
          <td class="mono-value num-col">${Number(a.baseline).toFixed(1)}%</td>
          <td><span class="status-badge offline">${esc(a.reason)}</span></td>
        </tr>`
        )
        .join("");
    }

    // Incident breakdown
    const sev = inc.by_severity || {};
    els.anIncCrit.textContent = String(sev.CRITICAL || 0);
    els.anIncWarn.textContent = String(sev.WARN || 0);
    els.anIncAuto.textContent = String(inc.auto_recovered || 0);
    els.anIncManual.textContent = String(inc.manual_resolved || 0);

    const byMet = inc.by_metric || [];
    if (!byMet.length) {
      els.anIncidentMetricBars.innerHTML = `<p class="muted-small">No alert incidents recorded in the selected window.</p>`;
    } else {
      const maxM = Math.max(1, ...byMet.map((m) => m.count));
      els.anIncidentMetricBars.innerHTML = byMet
        .map(
          (m) => `
        <div class="inc-bar-row">
          <div class="inc-bar-head">
            <span>${esc(m.metric)}</span>
            <span class="mono-value muted-small">${m.count}</span>
          </div>
          <div class="inc-bar-track">
            <div class="inc-bar-fill" style="width:${((m.count / maxM) * 100).toFixed(1)}%"></div>
          </div>
        </div>`
        )
        .join("");
    }

    drawAllAnalyticsCharts();
  }

  function drawAllAnalyticsCharts() {
    drawAnalyticsAnomalyChart();
    drawAnalyticsPercentileChart();
    drawAnalyticsHostChart();
    drawAnalyticsDistChart();
    drawAnalyticsForecastChart();
  }

  async function fetchAnalytics() {
    try {
      const res = await fetch(
        `/api/analytics?range=${encodeURIComponent(analyticsRange)}&host=${encodeURIComponent(analyticsHost)}`
      );
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      if (data.analytics) {
        renderAnalytics(data.analytics);
      }
    } catch (err) {
      if (els.anTrendHover) {
        els.anTrendHover.textContent = `Unable to load analytics: ${err.message}`;
      }
    }
  }

  if (els.analyticsRangeSelect) {
    els.analyticsRangeSelect.addEventListener("change", (e) => {
      analyticsRange = e.target.value || "24h";
      analyticsHoverIndex = null;
      fetchAnalytics();
    });
  }
  if (els.analyticsHostSelect) {
    els.analyticsHostSelect.addEventListener("change", (e) => {
      analyticsHost = e.target.value || "all";
      analyticsHoverIndex = null;
      fetchAnalytics();
    });
  }
  if (els.refreshAnalyticsBtn) {
    els.refreshAnalyticsBtn.addEventListener("click", fetchAnalytics);
  }
  if (els.exportAnalyticsBtn) {
    els.exportAnalyticsBtn.addEventListener("click", () => {
      if (!latestAnalytics) return;
      const blob = new Blob([JSON.stringify(latestAnalytics, null, 2)], {
        type: "application/json;charset=utf-8;",
      });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `server_analytics_${analyticsRange}.json`;
      a.click();
      URL.revokeObjectURL(url);
    });
  }

  function redrawAllVisibleCharts() {
    if (!document.getElementById("panel-overview").classList.contains("hidden")) {
      drawMainStage();
    }
    if (!document.getElementById("panel-analytics").classList.contains("hidden")) {
      drawAllAnalyticsCharts();
    }
    if (!document.getElementById("panel-services").classList.contains("hidden")) {
      drawServicesLatencyChart();
    }
    if (!document.getElementById("panel-history").classList.contains("hidden")) {
      drawHistoryTrendChart();
    }
  }

  window.addEventListener("resize", () => redrawAllVisibleCharts());

  function updateBulletBar(fillEl, barEl, pct, warnThr, critThr) {
    const clamped = Math.max(0, Math.min(100, pct));
    fillEl.style.width = `${clamped}%`;
    barEl.setAttribute("aria-valuenow", String(clamped));
    fillEl.classList.remove("warn", "crit");
    if (clamped >= critThr) {
      fillEl.classList.add("crit");
    } else if (clamped >= warnThr) {
      fillEl.classList.add("warn");
    }
  }

  // Process Inspector & Table
  function showProcessInspector(proc) {
    selectedProcess = proc;
    sigtermArmedPid = null;
    els.procInspector.classList.remove("hidden");
    els.piTitle.textContent = proc.command;
    els.piMeta.textContent = `PID #${proc.pid} · ${proc.user} · state ${proc.state || "?"} · ${proc.rss_mb ?? "--"} MB RSS`;
    els.piCmdline.textContent = proc.cmdline || proc.command;
    els.piSigtermBtn.textContent = "Stop (SIGTERM)";
    els.piSigtermBtn.disabled = proc.pid <= 1;
    els.piNote.classList.add("hidden");
    renderProcesses();
  }

  els.piCloseBtn.addEventListener("click", () => {
    selectedProcess = null;
    sigtermArmedPid = null;
    els.procInspector.classList.add("hidden");
    renderProcesses();
  });

  els.piSigtermBtn.addEventListener("click", async () => {
    if (!selectedProcess) return;
    if (sigtermArmedPid !== selectedProcess.pid) {
      sigtermArmedPid = selectedProcess.pid;
      els.piSigtermBtn.textContent = `Confirm SIGTERM #${selectedProcess.pid}`;
      return;
    }
    els.piSigtermBtn.disabled = true;
    try {
      const res = await fetch("/api/processes/signal", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ pid: selectedProcess.pid, node: activeNode }),
      });
      const data = await res.json();
      const result = data.result || {};
      els.piNote.classList.remove("hidden");
      els.piNote.textContent = result.ok
        ? `Sent SIGTERM to PID #${selectedProcess.pid} on ${activeNode.toUpperCase()}.`
        : `Failed: ${result.error || "Unknown error"}`;
      sigtermArmedPid = null;
      els.piSigtermBtn.textContent = "Stop (SIGTERM)";
      await fetchDashboard();
    } finally {
      els.piSigtermBtn.disabled = false;
    }
  });

  function renderProcesses() {
    const query = (els.procFilterInput.value || "").trim().toLowerCase();
    const filtered = latestProcesses.filter(
      (p) =>
        !query ||
        String(p.command).toLowerCase().includes(query) ||
        String(p.user).toLowerCase().includes(query) ||
        String(p.pid).includes(query)
    );

    if (filtered.length === 0) {
      els.processTbody.innerHTML = `<tr><td colspan="5" class="state-cell">No matching running processes found.</td></tr>`;
      return;
    }

    const maxCpu = Math.max(10, ...filtered.map((p) => Number(p.cpu || 0)));
    const maxMem = Math.max(10, ...filtered.map((p) => Number(p.mem || 0)));

    els.processTbody.innerHTML = filtered
      .map((p) => {
        const cpu = Number(p.cpu || 0);
        const mem = Number(p.mem || 0);
        const cpuW = Math.min(100, (cpu / maxCpu) * 100).toFixed(0);
        const memW = Math.min(100, (mem / maxMem) * 100).toFixed(0);
        const isSel = selectedProcess && selectedProcess.pid === p.pid;
        return `
      <tr class="proc-row-clickable ${isSel ? "selected" : ""}" data-pid="${esc(p.pid)}">
        <td><strong>${esc(p.command)}</strong></td>
        <td class="mono-value">${esc(p.user)}</td>
        <td class="mono-value num-col proc-bar-cell">
          <span class="proc-bar-wrap">
            <span class="proc-bar-fill cpu" style="width:${cpuW}%"></span>
            <span class="proc-bar-text">${cpu.toFixed(1)}%</span>
          </span>
        </td>
        <td class="mono-value num-col proc-bar-cell">
          <span class="proc-bar-wrap">
            <span class="proc-bar-fill mem" style="width:${memW}%"></span>
            <span class="proc-bar-text">${mem.toFixed(1)}%</span>
          </span>
        </td>
        <td class="mono-value num-col">#${esc(p.pid)}</td>
      </tr>`;
      })
      .join("");

    els.processTbody.querySelectorAll(".proc-row-clickable").forEach((row) => {
      row.addEventListener("click", () => {
        const pid = Number(row.getAttribute("data-pid"));
        const found = latestProcesses.find((p) => p.pid === pid);
        if (found) showProcessInspector(found);
      });
    });
  }

  els.procFilterInput.addEventListener("input", renderProcesses);

  // Servers CRUD + Edit + Mute + Inspect + Probe Now
  function resetServerForm() {
    els.srvEditId.value = "";
    els.addServerForm.reset();
    document.getElementById("srv-os").value = "Ubuntu Linux";
    document.getElementById("srv-role").value = "Web / API Server";
    els.addServerHeading.textContent = "Register Server";
    els.serverFormHelper.textContent = "Add a host to the VM database for periodic TCP probes";
    els.saveServerBtn.textContent = "Save server";
    els.cancelServerEditBtn.classList.add("hidden");
  }

  els.cancelServerEditBtn.addEventListener("click", resetServerForm);

  function renderServers(servers) {
    latestServers = servers || [];
    els.navServerCount.textContent = String(latestServers.length);
    els.fleetSummaryBadge.textContent = `${latestServers.length} ${latestServers.length === 1 ? "server" : "servers"}`;

    if (latestServers.length === 0) {
      els.serversTbody.innerHTML = `<tr><td colspan="9" class="state-cell">No servers registered yet. Add a host using the form on the right.</td></tr>`;
      return;
    }

    els.serversTbody.innerHTML = latestServers
      .map((s) => {
        const badgeClass = s.muted
          ? "warn"
          : s.status === "ONLINE"
            ? "online"
            : s.status === "OFFLINE"
              ? "offline"
              : "warn";
        const statusLabel = s.muted
          ? "Muted"
          : s.status === "ONLINE"
            ? "Online"
            : s.status === "OFFLINE"
              ? "Offline"
              : "Unchecked";
        const cpuText =
          s.cpu_percent !== null && s.cpu_percent !== undefined
            ? `${Number(s.cpu_percent).toFixed(1)}%`
            : "--";
        const memText =
          s.mem_percent !== null && s.mem_percent !== undefined
            ? `${Number(s.mem_percent).toFixed(1)}%`
            : "--";
        const latText =
          s.latency_ms !== null && s.latency_ms !== undefined ? `${s.latency_ms} ms` : "--";
        const seenText = s.last_seen ? esc(s.last_seen) : "Never";
        const inspectBtn = s.node_id
          ? `<button type="button" class="btn btn-secondary btn-sm inspect-node-btn" data-node="${esc(s.node_id)}">Graphs</button>`
          : "";
        return `
      <tr>
        <td><span class="status-badge ${badgeClass}">${statusLabel}</span></td>
        <td><strong>${esc(s.name)}</strong><br><small class="muted-small">${esc(s.os_type)}</small></td>
        <td class="mono-value">${esc(s.ip_address)}<br><small class="muted-small">${esc(s.hostname)}</small></td>
        <td>${esc(s.role)}<br><small class="muted-small">${esc(s.environment)}</small></td>
        <td class="mono-value num-col">${cpuText}</td>
        <td class="mono-value num-col">${memText}</td>
        <td class="mono-value num-col">${latText}</td>
        <td class="mono-value">${seenText}</td>
        <td>
          <div class="action-group">
            ${inspectBtn}
            <button type="button" class="btn btn-secondary btn-sm edit-server-btn" data-id="${esc(s.id)}">Edit</button>
            <button type="button" class="btn btn-secondary btn-sm mute-server-btn" data-id="${esc(s.id)}" data-muted="${s.muted ? "1" : "0"}">${s.muted ? "Unmute" : "Mute"}</button>
            <button type="button" class="btn btn-secondary btn-sm delete-server-btn" data-id="${esc(s.id)}">Remove</button>
          </div>
        </td>
      </tr>`;
      })
      .join("");

    els.serversTbody.querySelectorAll(".inspect-node-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        activeNode = btn.getAttribute("data-node") || "wsl";
        els.nodeSelect.value = activeNode;
        savePrefs();
        switchTab("panel-overview");
        fetchDashboard();
      });
    });

    els.serversTbody.querySelectorAll(".edit-server-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const id = Number(btn.getAttribute("data-id"));
        const srv = latestServers.find((x) => x.id === id);
        if (!srv) return;
        els.srvEditId.value = String(srv.id);
        document.getElementById("srv-name").value = srv.name;
        document.getElementById("srv-hostname").value = srv.hostname;
        document.getElementById("srv-ip").value = srv.ip_address;
        document.getElementById("srv-env").value = srv.environment;
        document.getElementById("srv-os").value = srv.os_type;
        document.getElementById("srv-role").value = srv.role;
        els.addServerHeading.textContent = `Edit Server #${srv.id}`;
        els.serverFormHelper.textContent = "Update server details in the VM SQLite database";
        els.saveServerBtn.textContent = "Update server";
        els.cancelServerEditBtn.classList.remove("hidden");
      });
    });

    els.serversTbody.querySelectorAll(".mute-server-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const id = Number(btn.getAttribute("data-id"));
        const nextMuted = btn.getAttribute("data-muted") !== "1";
        await fetch("/api/servers/update", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ id, muted: nextMuted }),
        });
        await fetchDashboard();
      });
    });

    els.serversTbody.querySelectorAll(".delete-server-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const id = Number(btn.getAttribute("data-id"));
        await fetch("/api/servers/delete", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ id }),
        });
        await fetchDashboard();
      });
    });
  }

  // Port Checks CRUD + Edit + Mute + Uptime %
  function resetServiceForm() {
    els.svcEditId.value = "";
    els.addServiceForm.reset();
    document.getElementById("svc-host").value = "127.0.0.1";
    document.getElementById("svc-port").value = "8080";
    els.addServiceHeading.textContent = "Add Port Check";
    els.serviceFormHelper.textContent = "Monitor any TCP endpoint by host and port";
    els.saveServiceBtn.textContent = "Add port check";
    els.cancelServiceEditBtn.classList.add("hidden");
  }

  els.cancelServiceEditBtn.addEventListener("click", resetServiceForm);

  function renderServices(services) {
    latestServices = services || [];
    els.navServiceCount.textContent = String(latestServices.length);

    if (!document.getElementById("panel-services").classList.contains("hidden")) {
      drawServicesLatencyChart();
    }

    if (latestServices.length === 0) {
      els.servicesTbody.innerHTML = `<tr><td colspan="7" class="state-cell">No port checks configured yet.</td></tr>`;
      return;
    }

    els.servicesTbody.innerHTML = latestServices
      .map((svc) => {
        const badgeClass = svc.muted
          ? "warn"
          : svc.status === "ONLINE"
            ? "online"
            : svc.status === "OFFLINE"
              ? "offline"
              : "warn";
        const statusText = svc.muted
          ? "Muted"
          : svc.status === "ONLINE"
            ? "Open"
            : svc.status === "OFFLINE"
              ? "Unreachable"
              : "Pending";
        const latText =
          svc.latency_ms !== null && svc.latency_ms !== undefined
            ? `${svc.latency_ms} ms`
            : svc.status === "OFFLINE"
              ? "Timed out"
              : "--";
        const checkedNote = svc.last_checked
          ? `<br><small class="muted-small">${esc(svc.last_checked)}</small>`
          : "";
        const uptimeText =
          svc.uptime_percent !== null && svc.uptime_percent !== undefined
            ? `${Number(svc.uptime_percent).toFixed(1)}%<br><small class="muted-small">${svc.checks_ok}/${svc.checks_total}</small>`
            : "--";
        return `
      <tr>
        <td><span class="status-badge ${badgeClass}">${statusText}</span></td>
        <td><strong>${esc(svc.service_name)}</strong></td>
        <td class="mono-value">${esc(svc.host)}:${esc(svc.port)}</td>
        <td>${esc(svc.protocol)}</td>
        <td class="mono-value num-col">${uptimeText}</td>
        <td class="mono-value num-col">${latText}${checkedNote}</td>
        <td>
          <div class="action-group">
            <button type="button" class="btn btn-secondary btn-sm edit-service-btn" data-id="${esc(svc.id)}">Edit</button>
            <button type="button" class="btn btn-secondary btn-sm mute-service-btn" data-id="${esc(svc.id)}" data-muted="${svc.muted ? "1" : "0"}">${svc.muted ? "Unmute" : "Mute"}</button>
            <button type="button" class="btn btn-secondary btn-sm delete-service-btn" data-id="${esc(svc.id)}">Remove</button>
          </div>
        </td>
      </tr>`;
      })
      .join("");

    els.servicesTbody.querySelectorAll(".edit-service-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const id = Number(btn.getAttribute("data-id"));
        const svc = latestServices.find((x) => x.id === id);
        if (!svc) return;
        els.svcEditId.value = String(svc.id);
        document.getElementById("svc-name").value = svc.service_name;
        document.getElementById("svc-proto").value = svc.protocol;
        document.getElementById("svc-host").value = svc.host;
        document.getElementById("svc-port").value = svc.port;
        els.addServiceHeading.textContent = `Edit Port Check #${svc.id}`;
        els.serviceFormHelper.textContent = "Update TCP endpoint settings";
        els.saveServiceBtn.textContent = "Update check";
        els.cancelServiceEditBtn.classList.remove("hidden");
      });
    });

    els.servicesTbody.querySelectorAll(".mute-service-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const id = Number(btn.getAttribute("data-id"));
        const nextMuted = btn.getAttribute("data-muted") !== "1";
        await fetch("/api/services/update", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ id, muted: nextMuted }),
        });
        await fetchDashboard();
      });
    });

    els.servicesTbody.querySelectorAll(".delete-service-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const id = Number(btn.getAttribute("data-id"));
        await fetch("/api/services/delete", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ id }),
        });
        await fetchDashboard();
      });
    });
  }

  async function runProbeNow(btn) {
    if (btn) btn.disabled = true;
    const prevText = btn ? btn.textContent : "";
    if (btn) btn.textContent = "Probing...";
    try {
      await fetch("/api/probe/now", { method: "POST" });
      await fetchDashboard();
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.textContent = prevText;
      }
    }
  }

  els.probeServersBtn.addEventListener("click", () => runProbeNow(els.probeServersBtn));
  els.probeServicesBtn.addEventListener("click", () => runProbeNow(els.probeServicesBtn));

  // Alerts & Rules
  function renderAlerts(alerts, rules) {
    latestRules = { ...latestRules, ...(rules || {}) };
    maybeNotifyAlerts(alerts);

    const unacked = alerts.filter((a) => !a.acknowledged);
    els.navAlertCount.textContent = String(unacked.length);

    const ruleInputs = [
      els.ruleCpu,
      els.ruleCpuCrit,
      els.ruleMem,
      els.ruleMemCrit,
      els.ruleDisk,
      els.ruleDiskCrit,
      els.ruleCooldown,
      els.ruleRetention,
      els.ruleWebhook,
    ];
    if (!ruleInputs.includes(document.activeElement)) {
      els.ruleCpu.value = latestRules.cpu_warn;
      els.ruleCpuCrit.value = latestRules.cpu_crit;
      els.ruleMem.value = latestRules.mem_warn;
      els.ruleMemCrit.value = latestRules.mem_crit;
      els.ruleDisk.value = latestRules.disk_warn;
      els.ruleDiskCrit.value = latestRules.disk_crit;
      els.ruleCooldown.value = latestRules.cooldown_seconds;
      els.ruleRetention.value = latestRules.retention_days;
      els.ruleWebhook.value = latestRules.webhook_url || "";
    }

    if (alerts.length === 0) {
      els.alertsTbody.innerHTML = `<tr><td colspan="6" class="state-cell">No alerts triggered. All monitored metrics are within thresholds.</td></tr>`;
      return;
    }

    els.alertsTbody.innerHTML = alerts
      .map(
        (a) => `
      <tr>
        <td><span class="status-badge ${a.severity === "CRITICAL" ? "offline" : "warn"}">${esc(a.severity === "CRITICAL" ? "Critical" : "Warning")}</span></td>
        <td><strong>${esc(a.server_name)}</strong></td>
        <td>${esc(a.metric_name)} (<span class="mono-value">${esc(a.metric_value)}</span>)</td>
        <td>${esc(a.message)}</td>
        <td class="mono-value">${esc(a.created_at)}</td>
        <td>
          ${
            a.auto_resolved
              ? `<span class="status-badge online">Recovered</span>${a.resolved_at ? `<br><small class="muted-small mono-value">${esc(a.resolved_at)}</small>` : ""}`
              : a.acknowledged
                ? `<span class="muted-small">Resolved</span>`
                : `<button type="button" class="btn btn-secondary btn-sm ack-alert-btn" data-id="${esc(a.id)}">Mark resolved</button>`
          }
        </td>
      </tr>`
      )
      .join("");

    els.alertsTbody.querySelectorAll(".ack-alert-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const id = Number(btn.getAttribute("data-id"));
        await fetch("/api/alerts/ack", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ id }),
        });
        await fetchDashboard();
      });
    });
  }

  function renderDatabaseStatus(db, wslMetrics) {
    const authed = Boolean(db.db_authenticated ?? db.mysql_authenticated);
    const pingText = `${Number(db.latency_ms || 0).toFixed(1)} ms`;
    els.dbEndpointVal.textContent = `${db.host}:${db.port} (${db.database})`;
    els.dbTcpVal.textContent = db.tcp_reachable ? "Open (reachable)" : "Closed / unreachable";
    els.dbAuthVal.textContent = authed ? "Authenticated" : "Not authenticated";
    els.dbLatencyVal.textContent = pingText;
    els.kpiDbLatency.textContent = pingText;
    els.gridDbVal.textContent = pingText;
    els.dbRowsVal.textContent = String(db.stored_snapshots);
    els.dbSizeBadge.textContent = `${Number(db.db_size_kb || 0).toFixed(1)} KB`;
    els.dbModeBadge.textContent = authed ? "VM SQLite connected" : "Local buffer";

    if (
      els.dbUserInput &&
      document.activeElement !== els.dbUserInput &&
      !els.dbUserInput.value &&
      db.user
    ) {
      els.dbUserInput.value = db.user;
    }

    els.archWslDetail.textContent = `${wslMetrics.host.hostname} (${wslMetrics.host.wsl_ip})`;
    els.archBridgeBadge.textContent = `${db.port} (${pingText})`;

    if (authed) {
      els.globalHealthDot.className = "status-beacon ok";
      els.vmDbPillBadge.className = "status-badge online";
      els.vmDbPillBadge.textContent = "Connected";
      els.archVmBadge.className = "status-badge online";
      els.archVmBadge.textContent = "Connected";
      els.archVmDetail.textContent = `${db.database} (${db.stored_snapshots} saved · ${Number(db.db_size_kb || 0).toFixed(1)} KB)`;
      els.sparkDbSub.textContent = `Connected · ${db.stored_snapshots} saved`;
      els.dbErrorNote.textContent = `Connected to VirtualBox VM SQLite database '${db.database}' at ${db.host}:${db.port}.`;
      const m = latestMetrics || wslMetrics;
      const nodeLabel = activeNode === "vm" ? `VM (${m.host.hostname})` : `WSL2`;
      els.plainHealthSummary.textContent = `Healthy — ${nodeLabel} ${m.cpu_percent.toFixed(1)}% CPU, ${m.memory.percent.toFixed(1)}% RAM (${db.stored_snapshots} saved)`;
    } else {
      els.globalHealthDot.className = "status-beacon warn";
      els.vmDbPillBadge.className = "status-badge warn";
      els.vmDbPillBadge.textContent = "Buffering locally";
      els.archVmBadge.className = "status-badge warn";
      els.archVmBadge.textContent = "Buffer";
      els.sparkDbSub.textContent = db.tcp_reachable ? "Auth error · buffering" : "Unreachable · buffering";
      els.archVmDetail.textContent = db.tcp_reachable
        ? `Port ${db.port} open, authentication failed; buffering locally.`
        : `Port ${db.port} unreachable; buffering in WSL memory.`;
      els.dbErrorNote.textContent = db.error || "VM database unreachable; buffering in WSL memory.";
      els.plainHealthSummary.textContent = `WSL2 running (${wslMetrics.cpu_percent.toFixed(1)}% CPU), buffering locally until VM SQLite reconnects.`;
    }
  }

  function renderHistory(rows) {
    latestSnapshots = rows || [];
    els.navHistoryCount.textContent = String(latestSnapshots.length);
    els.historyCountLabel.textContent = `${latestSnapshots.length} ${latestSnapshots.length === 1 ? "record" : "records"}`;

    if (!document.getElementById("panel-history").classList.contains("hidden")) {
      historyHoveredIndex = null;
      els.historyHoverReadout.textContent = "Stored CPU, RAM, and Disk readings from VirtualBox VM SQLite";
      drawHistoryTrendChart();
    }

    if (latestSnapshots.length === 0) {
      els.historyTbody.innerHTML = `<tr><td colspan="8" class="state-cell">No readings saved in the ${RANGE_LABELS[historyRange] || historyRange}. Click "Record snapshot" or wait for the next collection cycle.</td></tr>`;
      return;
    }

    els.historyTbody.innerHTML = latestSnapshots
      .map(
        (r) => `
      <tr>
        <td class="mono-value num-col">#${esc(r.id)}</td>
        <td class="mono-value">${esc(r.recorded_at)}</td>
        <td><strong>${esc(r.hostname)}</strong></td>
        <td class="mono-value num-col">${Number(r.cpu_percent).toFixed(1)}%</td>
        <td class="mono-value num-col">${Number(r.load_1m).toFixed(2)}</td>
        <td class="mono-value num-col">${esc(r.mem_used_mb)} / ${esc(r.mem_total_mb)} MB (${Number(r.mem_percent).toFixed(1)}%)</td>
        <td class="mono-value num-col">${esc(r.disk_used_gb)} / ${esc(r.disk_total_gb)} GB (${Number(r.disk_percent).toFixed(1)}%)</td>
        <td><span class="status-badge ${r.storage_target === "vm_sqlite" || r.storage_target === "vm_mysql" ? "online" : "warn"}">${r.storage_target === "vm_sqlite" || r.storage_target === "vm_mysql" ? "VM SQLite" : "WSL Buffer"}</span></td>
      </tr>`
      )
      .join("");
  }

  // Logs viewer
  function renderLogLines() {
    const q = (els.logFilterInput.value || "").trim().toLowerCase();
    const lines = q
      ? latestLogLines.filter((l) => l.toLowerCase().includes(q))
      : latestLogLines;
    els.logConsoleOutput.textContent = lines.length ? lines.join("\n") : "No matching log lines.";
  }

  async function fetchLogs() {
    els.logConsoleOutput.textContent = "Loading logs...";
    try {
      const res = await fetch(`/api/logs?source=${encodeURIComponent(logSource)}&lines=100`);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      latestLogLines = data.lines || [];
      renderLogLines();
    } catch (err) {
      els.logConsoleOutput.textContent = `Unable to fetch logs: ${err.message}`;
    }
  }

  els.logSrcWsl.addEventListener("click", () => {
    logSource = "wsl";
    els.logSrcWsl.classList.add("active");
    els.logSrcWsl.setAttribute("aria-pressed", "true");
    els.logSrcVm.classList.remove("active");
    els.logSrcVm.setAttribute("aria-pressed", "false");
    fetchLogs();
  });

  els.logSrcVm.addEventListener("click", () => {
    logSource = "vm";
    els.logSrcVm.classList.add("active");
    els.logSrcVm.setAttribute("aria-pressed", "true");
    els.logSrcWsl.classList.remove("active");
    els.logSrcWsl.setAttribute("aria-pressed", "false");
    fetchLogs();
  });

  els.logFilterInput.addEventListener("input", renderLogLines);
  els.refreshLogsBtn.addEventListener("click", fetchLogs);

  async function fetchHistory() {
    els.historyTbody.innerHTML = `<tr><td colspan="8" class="state-cell">Loading saved database records...</td></tr>`;
    try {
      const res = await fetch(`/api/history?range=${encodeURIComponent(historyRange)}`);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      renderHistory(data.snapshots || []);
      if (chartWindow !== "live") {
        drawMainStage();
      }
    } catch (err) {
      els.historyTbody.innerHTML = `<tr><td colspan="8" class="state-cell">Unable to load history: ${esc(err.message)}</td></tr>`;
    }
  }

  function syncNodeOptions(nodes, resolvedActive) {
    if (!Array.isArray(nodes) || !nodes.length) return;
    activeNode = resolvedActive || "wsl";
    if (document.activeElement !== els.nodeSelect) {
      els.nodeSelect.innerHTML = nodes
        .map(
          (n) =>
            `<option value="${esc(n.id)}" ${n.id === activeNode ? "selected" : ""} ${!n.online ? "disabled" : ""}>${esc(n.label)}</option>`
        )
        .join("");
    }
  }

  async function fetchDashboard() {
    try {
      const res = await fetch(
        `/api/dashboard?range=${encodeURIComponent(historyRange)}&node=${encodeURIComponent(activeNode)}`
      );
      if (res.status === 401) {
        pollingActive = false;
        if (pollTimer) clearInterval(pollTimer);
        window.location.replace("/login");
        return;
      }
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();

      els.errorBanner.classList.add("hidden");
      syncNodeOptions(data.nodes, data.active_node);

      const m = data.metrics;
      const wslM = data.wsl_metrics || m;
      const h = m.host;
      const db = data.database;
      latestMetrics = m;
      latestDb = db;

      const stream = currentStream();
      if (!seededNode[activeNode] && activeNode === "wsl" && Array.isArray(data.snapshots) && data.snapshots.length > 0) {
        const seedRows = [...data.snapshots].reverse().slice(-24);
        seedRows.forEach((r) => {
          stream.push({
            ts: r.recorded_at,
            cpu: Number(r.cpu_percent || 0),
            cores: m.cpu_per_core || [],
            mem: Number(r.mem_percent || 0),
            disk: Number(r.disk_percent || 0),
            rx: Number(m.network.rx_rate_kbps || 0),
            tx: Number(m.network.tx_rate_kbps || 0),
            dbMs: Number(db.latency_ms || 0),
          });
        });
        seededNode[activeNode] = true;
      }

      stream.push({
        ts: m.timestamp,
        cpu: Number(m.cpu_percent || 0),
        cores: Array.isArray(m.cpu_per_core) ? m.cpu_per_core : [],
        mem: Number(m.memory.percent || 0),
        disk: Number(m.disk.percent || 0),
        rx: Number(m.network.rx_rate_kbps || 0),
        tx: Number(m.network.tx_rate_kbps || 0),
        dbMs: Number(db.latency_ms || 0),
      });
      if (stream.length > MAX_LIVE_SAMPLES) {
        liveStreams[activeNode] = stream.slice(-MAX_LIVE_SAMPLES);
      }

      els.hostIdentity.textContent = `${h.hostname} (${h.distro}) connected to VM SQLite (${db.host}:${db.port})`;
      els.lastUpdatedVal.textContent = `Updated ${m.timestamp}`;

      els.cpuPercentVal.textContent = `${m.cpu_percent.toFixed(1)}%`;
      els.sparkCpuSub.textContent = `${h.cpu_cores} cores · load ${h.load_avg[0]}`;
      els.gridCpuVal.textContent = `${m.cpu_percent.toFixed(1)}%`;

      els.memPercentVal.textContent = `${m.memory.percent.toFixed(1)}%`;
      els.sparkMemSub.textContent = `${m.memory.used_mb} / ${m.memory.total_mb} MB`;
      els.gridMemVal.textContent = `${m.memory.percent.toFixed(1)}%`;

      els.diskPercentVal.textContent = `${m.disk.percent.toFixed(1)}%`;
      els.sparkDiskSub.textContent = `${m.disk.used_gb} / ${m.disk.total_gb} GB`;

      const totalRate = (m.network.rx_rate_kbps + m.network.tx_rate_kbps).toFixed(1);
      els.netRateVal.textContent = `${totalRate} KB/s`;
      els.sparkNetSub.textContent = `RX ${m.network.rx_rate_kbps} · TX ${m.network.tx_rate_kbps}`;
      els.gridNetVal.textContent = `${totalRate} KB/s`;

      latestProcesses = m.processes || [];
      renderProcesses();
      renderServers(data.servers || []);
      renderServices(data.services || []);
      renderAlerts(data.alerts || [], data.rules || latestRules);
      renderDatabaseStatus(db, wslM);
      renderHistory(data.snapshots || []);

      // Allocation bullet bars + thresholds
      els.allocCpuVal.textContent = `${m.cpu_percent.toFixed(1)}% (warn ${latestRules.cpu_warn}% / crit ${latestRules.cpu_crit}%)`;
      els.allocCpuThr.style.left = `${Math.min(99, latestRules.cpu_warn)}%`;
      els.allocCpuCrit.style.left = `${Math.min(99, latestRules.cpu_crit)}%`;
      updateBulletBar(els.cpuFill, els.cpuMeterBar, m.cpu_percent, latestRules.cpu_warn, latestRules.cpu_crit);

      els.allocMemVal.textContent = `${m.memory.used_mb} / ${m.memory.total_mb} MB (${m.memory.percent.toFixed(1)}%)`;
      els.allocMemThr.style.left = `${Math.min(99, latestRules.mem_warn)}%`;
      els.allocMemCrit.style.left = `${Math.min(99, latestRules.mem_crit)}%`;
      updateBulletBar(els.memFill, els.memMeterBar, m.memory.percent, latestRules.mem_warn, latestRules.mem_crit);
      els.memFreeVal.textContent = `${m.memory.available_mb} MB free`;
      els.swapUsedVal.textContent = `Swap ${m.memory.swap_used_mb} / ${m.memory.swap_total_mb} MB`;

      els.allocDiskVal.textContent = `${m.disk.used_gb} / ${m.disk.total_gb} GB (${m.disk.percent.toFixed(1)}%)`;
      els.allocDiskThr.style.left = `${Math.min(99, latestRules.disk_warn)}%`;
      els.allocDiskCrit.style.left = `${Math.min(99, latestRules.disk_crit)}%`;
      updateBulletBar(els.diskFill, els.diskMeterBar, m.disk.percent, latestRules.disk_warn, latestRules.disk_crit);
      els.diskFreeVal.textContent = `${m.disk.free_gb} GB free`;

      const disks = Array.isArray(m.disks) && m.disks.length ? m.disks : [m.disk];
      els.diskMountsCount.textContent = `${disks.length} ${disks.length === 1 ? "mount" : "mounts"}`;
      els.mountsList.innerHTML = disks
        .slice(0, 4)
        .map(
          (d) =>
            `<li><span class="mono-value">${esc(d.mount)}</span><span class="mono-value muted-small">${d.used_gb}/${d.total_gb} GB (${Number(d.percent).toFixed(1)}%)</span></li>`
        )
        .join("");

      const ifaces = Array.isArray(m.network.interfaces) ? m.network.interfaces : [];
      els.interfacesList.innerHTML = ifaces.length
        ? ifaces
            .slice(0, 4)
            .map(
              (n) =>
                `<li><span class="mono-value">${esc(n.interface)}</span><span class="mono-value muted-small">↓${n.rx_mb} / ↑${n.tx_mb} MB</span></li>`
            )
            .join("")
        : `<li class="muted-small">No interfaces reported</li>`;

      const rxTot = Number(m.network.rx_total_mb || 0);
      const txTot = Number(m.network.tx_total_mb || 0);
      const netSum = rxTot + txTot;
      const rxPct = netSum > 0 ? (rxTot / netSum) * 100 : 50;
      els.allocNetVal.textContent = `${rxTot.toFixed(2)} MB / ${txTot.toFixed(2)} MB`;
      els.netRxShare.style.width = `${rxPct.toFixed(1)}%`;
      els.netTxShare.style.width = `${(100 - rxPct).toFixed(1)}%`;
      els.netRxTxVal.textContent = `RX ${m.network.rx_rate_kbps} / TX ${m.network.tx_rate_kbps} KB/s`;
      els.netIpsVal.textContent = `${h.wsl_ip} to ${h.windows_host_gateway}`;

      updateStageMetadata();
      redrawAllVisibleCharts();
    } catch (err) {
      els.globalHealthDot.className = "status-beacon err";
      els.errorBanner.classList.remove("hidden");
      els.errorBannerText.textContent = `Unable to reach WSL server: ${err.message}`;
    }
  }

  function schedulePolling() {
    if (pollTimer) clearInterval(pollTimer);
    if (pollingActive) {
      pollTimer = setInterval(fetchDashboard, pollIntervalMs);
    }
  }

  els.togglePollBtn.addEventListener("click", () => {
    pollingActive = !pollingActive;
    els.togglePollBtn.textContent = pollingActive ? "Pause" : "Resume";
    if (pollingActive) fetchDashboard();
    schedulePolling();
  });

  els.pollInterval.addEventListener("change", (e) => {
    pollIntervalMs = Number(e.target.value) || 2000;
    savePrefs();
    schedulePolling();
  });

  els.chartRangeSelect.addEventListener("change", (e) => {
    chartWindow = e.target.value || "live";
    mainHoveredIndex = null;
    els.mainGraphHoverHint.textContent = "Hover graph to inspect sample";
    if (chartWindow !== "live") {
      historyRange = chartWindow;
      if (els.historyRangeSelect) els.historyRangeSelect.value = historyRange;
      fetchHistory();
    } else {
      updateStageMetadata();
      drawMainStage();
    }
  });

  els.historyRangeSelect.addEventListener("change", (e) => {
    historyRange = e.target.value || "15m";
    if (chartWindow !== "live") {
      chartWindow = historyRange;
      els.chartRangeSelect.value = chartWindow;
    }
    fetchHistory();
  });

  els.recordSnapshotBtn.addEventListener("click", async () => {
    els.recordSnapshotBtn.disabled = true;
    try {
      await fetch("/api/snapshots/record", { method: "POST" });
      await fetchDashboard();
    } finally {
      els.recordSnapshotBtn.disabled = false;
    }
  });

  els.addServerForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const editId = els.srvEditId.value.trim();
    const payload = {
      name: document.getElementById("srv-name").value.trim(),
      hostname: document.getElementById("srv-hostname").value.trim(),
      ip_address: document.getElementById("srv-ip").value.trim(),
      environment: document.getElementById("srv-env").value,
      os_type: document.getElementById("srv-os").value.trim(),
      role: document.getElementById("srv-role").value.trim(),
    };
    if (editId) {
      payload.id = Number(editId);
      await fetch("/api/servers/update", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
    } else {
      await fetch("/api/servers", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      await fetch("/api/probe/now", { method: "POST" });
    }
    resetServerForm();
    await fetchDashboard();
  });

  els.addServiceForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const editId = els.svcEditId.value.trim();
    const payload = {
      service_name: document.getElementById("svc-name").value.trim(),
      protocol: document.getElementById("svc-proto").value,
      host: document.getElementById("svc-host").value.trim(),
      port: Number(document.getElementById("svc-port").value) || 80,
    };
    if (editId) {
      payload.id = Number(editId);
      await fetch("/api/services/update", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
    } else {
      await fetch("/api/services", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      await fetch("/api/probe/now", { method: "POST" });
    }
    resetServiceForm();
    await fetchDashboard();
  });

  els.alertRulesForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const payload = {
      cpu_warn: Number(els.ruleCpu.value),
      cpu_crit: Number(els.ruleCpuCrit.value),
      mem_warn: Number(els.ruleMem.value),
      mem_crit: Number(els.ruleMemCrit.value),
      disk_warn: Number(els.ruleDisk.value),
      disk_crit: Number(els.ruleDiskCrit.value),
      cooldown_seconds: Number(els.ruleCooldown.value),
      retention_days: Number(els.ruleRetention.value),
      webhook_url: els.ruleWebhook.value.trim(),
    };
    await fetch("/api/alerts/rules", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    els.rulesSavedBadge.textContent = "Saved to VM DB";
    await fetchDashboard();
  });

  els.testWebhookBtn.addEventListener("click", async () => {
    els.testWebhookBtn.disabled = true;
    els.webhookStatusNote.classList.remove("hidden");
    els.webhookStatusNote.textContent = "Sending test webhook...";
    try {
      const res = await fetch("/api/alerts/webhook-test", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ webhook_url: els.ruleWebhook.value.trim() }),
      });
      const data = await res.json();
      const r = data.result || {};
      els.webhookStatusNote.textContent = r.ok
        ? `Webhook test delivered (HTTP ${r.status}).`
        : `Webhook test failed: ${r.error || "Check URL"}`;
    } finally {
      els.testWebhookBtn.disabled = false;
    }
  });

  els.ackAllAlertsBtn.addEventListener("click", async () => {
    await fetch("/api/alerts/ack-all", { method: "POST" });
    await fetchDashboard();
  });

  els.triggerTestAlertBtn.addEventListener("click", async () => {
    await fetch("/api/alerts/test", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        server_name: "Primary App Node",
        severity: "WARNING",
        metric_name: "Processor Load Check",
        metric_value: "84.2%",
        message: "Sample warning alert saved to VirtualBox VM database.",
      }),
    });
    await fetchDashboard();
  });

  els.pruneDbBtn.addEventListener("click", async () => {
    els.pruneDbBtn.disabled = true;
    try {
      await fetch("/api/db/prune", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ retention_days: latestRules.retention_days }),
      });
      await fetchDashboard();
    } finally {
      els.pruneDbBtn.disabled = false;
    }
  });

  els.exportCsvBtn.addEventListener("click", () => {
    if (!latestSnapshots.length) return;
    const headers = [
      "id",
      "recorded_at",
      "hostname",
      "cpu_percent",
      "load_1m",
      "mem_used_mb",
      "mem_total_mb",
      "mem_percent",
      "disk_used_gb",
      "disk_total_gb",
      "disk_percent",
      "storage_target",
    ];
    const csvRows = [
      headers.join(","),
      ...latestSnapshots.map((r) => headers.map((k) => JSON.stringify(r[k] ?? "")).join(",")),
    ];
    const blob = new Blob([csvRows.join("\n")], { type: "text/csv;charset=utf-8;" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = "server_telemetry_snapshots.csv";
    a.click();
    URL.revokeObjectURL(url);
  });

  els.exportJsonBtn.addEventListener("click", () => {
    if (!latestSnapshots.length) return;
    const blob = new Blob([JSON.stringify(latestSnapshots, null, 2)], {
      type: "application/json;charset=utf-8;",
    });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = "server_telemetry_snapshots.json";
    a.click();
    URL.revokeObjectURL(url);
  });

  els.dbConfigForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const payload = {
      host: els.dbHostInput.value.trim(),
      port: Number(els.dbPortInput.value) || 3306,
      user: els.dbUserInput.value.trim(),
      password: els.dbPassInput.value,
      database: els.dbNameInput.value.trim(),
    };
    await fetch("/api/db/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    await fetchDashboard();
  });

  async function checkAuthSession() {
    try {
      const res = await fetch("/api/auth/me");
      if (!res.ok) return;
      const data = await res.json();
      if (data.auth_enabled) {
        if (!data.authenticated) {
          window.location.replace("/login");
          return;
        }
        if (els.sidebarAuthBar) {
          els.sidebarAuthBar.classList.remove("hidden");
        }
        if (els.authUserLabel && data.user) {
          els.authUserLabel.textContent = data.user;
        }
      }
    } catch {
      // ignore transient errors; main fetch will handle
    }
  }

  if (els.logoutBtn) {
    els.logoutBtn.addEventListener("click", async () => {
      els.logoutBtn.disabled = true;
      try {
        await fetch("/api/auth/logout", { method: "POST" });
      } finally {
        window.location.replace("/login");
      }
    });
  }

  checkAuthSession();
  fetchDashboard();
  schedulePolling();
})();
