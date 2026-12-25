/* ============================================================
 TokenMonitor — App bootstrap
 应用启动 / 全局状态 / 页面数据接线 / 主题控制器 / 轮询注册。
 职责
 - loadConfig：/api/config（主题、刷新间隔、服务器地址）
 - 主题控制器：dark/light/system + 系统主题实时跟随（UI-001）
 - 状态处理：Online/Offline/Stale +  全局 InfoBar
 - 各页面数据刷新函数 + LM.poll 任务注册（中央调度器）
 - 每 section 独立失败（一个 API 失败不拖垮其他）
 ============================================================ */
(function () {
  "use strict";

  var F = LM.fmt, api = LM.api, ui = LM.ui, charts = LM.charts;
  var $ = function (id) { return document.getElementById(id); };

  // 初始值 = 代码默认（2s）；/api/config 到达后以服务端配置为准（需刷新页面
  // 才重新计算 R——轮询任务注册在 config 返回前完成，1.2 起默认 2s）
  var cfgUi = {
    refreshIntervalSeconds: 2,
    dailyDefaultDays: 7,   // 与服务端默认一致（默认 7 天）——
    theme: "system",
  };

  /* ================= 全局状态 ================= */
  var state = {
    online: null,          // null=尚未取得 / true / false
    provider: "llamacpp",  // 1.3.0：llamacpp / strata（/api/status provider；驱动布局）
    lastSuccessTs: null,   // 最近一次 server_online===true 的 last_update（epoch s）
    config: null,          // /api/status 的 config 块
    dailyData: [],         // /api/daily 行（当前范围）
    dailyRange: 30,        // Usage 页当前范围天数（all 模式不使用）
    dailyRangeMode: "7d", //today | 7d | 30d | month | all | custom（默认 7 天）
    dailyRangeMeta: null,  // /api/daily 的 range 元数据（mode/start/end/today/server_now_hhmm）
    dailyRowsFull: null,   // 1.6 阶段三：按 range 全日期展开的日行（缺失日补 _missing 占位），仅供趋势图
    usageSummary: null,    // /api/usage-summary 区间聚合（使用汇总卡数字来源）
    customRange: null,     // custom 模式的 {start_date, end_date}（服务器本机日历日）
    trendGran: "day",      // 趋势粒度：day（按天）| hour（按小时，今天）
    usageChartMode: "all", // 1.7 任务书 :75：趋势图口径 all（全部 Token）| compute（仅实际计算）
    todayHourly: null,     // /api/today-hourly（今天逐小时桶）
    todayHourlyFetched: false, // 今天范围下小时档是否已拉过一次（避免重复请求）
    usageFresh: { ok: false, failedAt: null }, // 1.6 风险3：usage-summary 请求级成败（badge 证据）
    liveSamples: [],       // /api/live 60 分钟
    gpuStatus: null,       
    gpuLive: null,         // /api/gpu/live（当前范围）
    gpuRangeMinutes: 60,
    gpuVisible: {},
    gpuSelectedUuid: null, // 1.7 Iris：单设备聚焦——当前选中设备 uuid（驱动当前设备卡/趋势图/进程表）
    gpuAdvOpen: {},        // Round-4：高级信息 details 展开态（uuid -> bool；重建卡片保留）
    gpuProcShowAll: false, // Round-4：GPU 进程 >20 默认折叠，true=显示全部
    gpuPickSig: null,      // UI-002：detected 签名
    mtp: null,             // /api/mtp（今日；兼容保留）
    mtpPositions: [],
    mtpRange: "today",     // MTP 范围：today | 7 | 30 | all（控制整个 MTP Section）
    mtpGran: "day",       // 1.5.0 B10：MTP 趋势粒度：day | week | month（纯前端分桶，不重取数）
    mtpData: null,         // /api/mtp/range 响应（summary + days + positions）
    throughputRangeMinutes: 60, // Token 吞吐率范围：15/60/360/1440
    ovThroughputMinutes: 60, // 1.6 阶段三：概览吞吐图窗口 5/15/60 分钟（后端同步重查）
    throughputData: null,  // /api/throughput 响应（samples + window_avg）
    strataLatency: null,       // 1.5.0 B3：/api/strata/latency?series=true 时序缓存（retheme 重绘用）
    strataLive: null,          // 1.3.0：/api/strata/live 最近响应（性能页 Strata 段数据源）
    strataReqsExpanded: null,  // 1.3.2："查看更多"全量请求列表（null=用轮询缓存）
    realtime: null,            // 1.3.3：/api/realtime 最近响应（1s 前台轮询；
                               // 性能页"当前状态"区块 + 新鲜度 badge 的单一数据源；
                               // sequence/sample_timestamp 竞态防护，§23）
    slotsData: null,       // /api/llama/slots 响应（活跃 Slot 统计来源）
    pollIntervalSec: 2,    // 采集间隔（默认 2s，config 到达后按实际值；缺口阈值 = poll*3；新鲜度 > 3*interval）
    quality: null,         
    health: null,          
    events: [],            // /api/events（History 页监控事件）
    lastUpdateTs: null,    // 最近一次采样的 last_update（epoch s）
    lastStatusRefresh: 0,  // 最近一次 /api/status 轮询完成时刻（epoch ms）— 倒计时基准
    statusBackendOk: true, // 后端（非 llama）是否可达
    ovSummary: null,       // 最近一次 /api/summary（Overview 今日卡）
    serverUrlText: "",     // 当前服务器地址（设置页连接状态复用）
    // ===== Round-5 History 页 =====
    historyRange: "7d",        // 24h | 7d | 30d | all | custom
    historyCustom: null,       // custom 模式 {start_date, end_date}
    historySummary: null,      // /api/history/summary（随 Range 变化）
    historyTrend: null,        // /api/history/trend（points + bucket）
    historyGen: 0,             // Summary/Trend Range 切换 race 防护（§296-304）
    histGapsGen: 0,           // 缺口分页独立 gen（与 events 互不干扰）
    histEventsGen: 0,         // 事件分页独立 gen
    histGaps: [], histGapsCursor: null, histGapsHasMore: false, histGapsLoading: false, histGapsShowAll: false, histAggAt: 0,
    histGapSource: "", histGapRisk: "", histGapExpanded: {}, histGapBucket: null,
    histEvents: [], histEventsCursor: null, histEventsHasMore: false, histEventsLoading: false,
    histEventCategory: "", histEventSeverity: "", histEventSearch: "",
    histEventSource: "", histEventServer: "", histEventModel: "", // v1.7 Iris：来源（提供商）/服务器/模型筛选
    histFacetsRange: "", // v1.7 Iris：服务器/模型 facets 缓存标记（range params）
  };

  /* 用量页控件句柄（loadConfig 创建后写入；setDailyRangeMode 回写选中态用） */
  var usageRangeSeg = null;  // 时间范围分段（今天/7天/30天/本月/全部）
  var usageTrendSeg = null;  // 趋势粒度分段（按天/按小时）
  var usageChartModeSeg = null; // 1.7 任务书 :75：图表口径分段（全部/仅计算，缓存复用率≥30% 才显示）
  var customPopoverOpen = false;
  /* 推理性能页控件句柄（loadConfig 创建后写入） */
  var perfTpsSeg = null;   // Token 吞吐率范围分段（15分钟/1小时/6小时/24小时）
  var perfMtpSeg = null;   // MTP 范围分段（今天/7天/30天/全部）

  /* 连续失败容忍统一走 LM.poll.streakFail / LM.poll.streakOk（polling.js，
  1.2.1：<5 次连续失败保留上次数据与状态，>=5 次才切换失败态）。 */

  function setText(id, text, cls) {
    var el = $(id);
    if (!el) return;
    el.textContent = text;
    if (cls !== undefined) el.className = el.className.split(" ").filter(function (c) {
      return c !== "dim" && c !== "stat-hint";
    }).join(" ") + (cls ? " " + cls : "");
  }

  /* ================= 主题控制器（；UI-001 修复） ================= */
  var themeMode = cfgUi.theme;      // dark | light | system（配置值）
  var resolvedTheme = "dark";
  var systemMq = null;

  function systemIsLight() {
    return window.matchMedia && window.matchMedia("(prefers-color-scheme: light)").matches;
  }

  function applyTheme(mode) {
    if (mode !== "dark" && mode !== "light" && mode !== "system") mode = "system";
    themeMode = mode;
    resolvedTheme = mode === "system" ? (systemIsLight() ? "light" : "dark") : mode;
    document.documentElement.setAttribute("data-theme", resolvedTheme);
    charts.setTheme(resolvedTheme);
    // UI-014：主题切换后全量重绘所有已初始化图表（含空态检查）
    charts.retheme(chartRenderers());
  }

  function chartRenderers() {
    return {
      chartUsage: function () { renderUsageTrend(); },
      chartTps: function () {
        if (state.throughputData) {
          // 1.6 阶段五：双图（Prompt/Decode 独立 Y 轴，共享时间轴）
          charts.renderDualTpsChart("chartTpsBox", "chartTps", state.throughputData.samples || [], {
            pollIntervalSec: state.pollIntervalSec,
            lastActivityTs: state.throughputData.last_activity_ts,
            availableMinutes: state.throughputData.available_minutes,
            requestedMinutes: state.throughputData.minutes,
            gaps: state.throughputData.gaps,
            downsampled: !!(state.throughputData.downsample && state.throughputData.downsample.applied),
          });
        }
      },
      chartMtp: function () {
        if (state.mtpData) charts.renderMtpChart("chartMtpBox", "chartMtp", state.mtpData.days || []);
      },
      chartMtpPos: function () {
        if (state.mtpData) charts.renderMtpPosChart("chartMtpPosBox", "chartMtpPos", state.mtpData.positions || []);
      },
      chartLatTrend: function () {
        charts.renderLatencyTrendChart("chartLatTrendBox", "chartLatTrend", state.strataLatency);
      },
      // 1.7 Iris：并发趋势（性能页高级分析区；与吞吐图同源采样、同窗口）
      chartConc: function () { renderConcChart(); },
      chartGpuUtil: function () { charts.renderGpuUtilChart("chartGpuUtilBox", "chartGpuUtil", state.gpuLive, state.gpuVisible); },
      chartGpuPower: function () { charts.renderGpuPowerChart("chartGpuPowerBox", "chartGpuPower", state.gpuLive, state.gpuVisible); },
      chartGpuTemp: function () { charts.renderGpuTempChart("chartGpuTempBox", "chartGpuTemp", state.gpuLive, state.gpuVisible); },
      chartGpuFan: function () { charts.renderGpuFanChart("chartGpuFanBox", "chartGpuFan", state.gpuLive, state.gpuVisible); },
      chartGpuClock: function () { charts.renderGpuClockChart("chartGpuClockBox", "chartGpuClock", state.gpuLive, state.gpuVisible); },
      // 1.1 系统页图表（数据源 LM.system 的 /api/system/live + summary）
      chartSysCpu: function () { if (LM.system) charts.renderSysCpuChart("chartSysCpuBox", "chartSysCpu", LM.system.getLive() || [], LM.system.getLiveSummary() || {}); },
      chartSysMem: function () { if (LM.system) charts.renderSysMemChart("chartSysMemBox", "chartSysMem", LM.system.getLive() || [], LM.system.getLiveSummary() || {}); },
      chartSysDisk: function () { if (LM.system) charts.renderSysDiskChart("chartSysDiskBox", "chartSysDisk", LM.system.getLive() || []); },
      chartSysNet: function () { if (LM.system) charts.renderSysNetChart("chartSysNetBox", "chartSysNet", LM.system.getLive() || []); },
      chartSysPower: function () { if (LM.system) charts.renderSysPowerChart("chartSysPowerBox", "chartSysPower", LM.system.getLive() || [], LM.system.getLiveSummary() || {}); },
    };
  }

  function bindSystemThemeListener() {
    if (!window.matchMedia) return;
    if (systemMq) {
      systemMq.removeEventListener("change", onSystemTheme);
      systemMq = null;
    }
    if (themeMode === "system") {
      systemMq = window.matchMedia("(prefers-color-scheme: light)");
      systemMq.addEventListener("change", onSystemTheme); // UI-001：实时跟随
    }
  }

  function onSystemTheme() {
    if (themeMode === "system") applyTheme("system");
  }

  function setThemeMode(mode) {
    applyTheme(mode);
    bindSystemThemeListener();
  }

  /* ================= Server Status（Overview + 全局） ================= */
  function setStatValue(id, text) {
    var el = $(id);
    if (!el) return;
    el.textContent = text;
    el.classList.toggle("dim", text === F.NA);
  }

  function applyStatus(data) {
    state.online = data.server_online === true ? true : (data.server_online === false ? false : null);
    state.config = data.config || null;

    // 1.3.0：推理后端（llamacpp/strata）——驱动性能页专属段显隐与状态文案
    state.provider = data.provider === "strata" ? "strata" : "llamacpp";
    applyProviderLayout(state.provider);
    // 概览服务卡：后端名称（ss-name 首个文本节点；不覆盖状态徽章子元素）
    var svcName = $("ovServiceName");
    if (svcName && svcName.firstChild && svcName.firstChild.nodeType === 3) {
      svcName.firstChild.nodeValue = (data.provider_display === "Strata") ? "Strata " : "llama.cpp ";
    }

    // 全局状态徽章（Overview 顶部 + 页面内 server 卡）。
    // 1.1：优先用 server_state（ready/loading/unavailable 三态，来自 llama-server 探活）；
    // 无该字段时回退既有 online/offline 逻辑（旧后端兼容）。
    // 1.3.0：Strata 多态（server_state + server_state_label 后端已给中文文案）。
    // 1.3.2：llama.cpp 扩展态（sleeping/auth_error/degraded）+ Strata 全态统一映射。
    // 后端提供的 server_state_label 优先（Strata 文案来自后端）；llama 态前端兜底。
    var SS_STATE_BADGES = {
      ready: ["online", "就绪"],
      loading: ["warning", "模型加载中"],
      unavailable: ["offline", "不可用"],
      sleeping: ["paused", "休眠中"],
      auth_error: ["error", "认证失败"],
      degraded: ["warning", "运行异常"],
      busy: ["online", "忙碌"],
      monitoring_error: ["error", "监控异常"],
      unreachable: ["offline", "不可达"],
      waiting: ["paused", "等待连接"],
      detecting: ["paused", "检测中"]
    };
    var ss = data.server_state;
    var ssLabel = data.server_state_label;
    var ssBadge = null;
    if (ss && SS_STATE_BADGES[ss]) {
      ssBadge = SS_STATE_BADGES[ss][0];
      if (!ssLabel) ssLabel = SS_STATE_BADGES[ss][1];
    }
    if (ssBadge) {
      ui.setStatusBadge($("ovServerState"), ssBadge, ssLabel || undefined);
    } else {
      ui.setStatusBadge($("ovServerState"),
        state.online === true ? "online" : state.online === false ? "offline" : "paused",
        state.online === null ? "检测中" : undefined);
    }

    // 概览：当前模型行（别名 · 量化 · 规模 · 参数量；来自 /api/status 内嵌摘要）。
    // 1.1.4 精修：model_ftype 原样是 "Q4_K - Medium"（量化 - 规模），前端展示时
    // 拆成 "Q4_K · Medium"（视觉层；后端 model_ftype 不动）。
    // 1.3.0：Strata 后端无 llama_model，用 strata 块（模型名 + 上下文）。
    var ovModel = $("ovModelLine");
    if (ovModel) {
      var m = data.llama_model;
      var parts = [];
      if (m) {
        if (m.model_alias) parts.push(m.model_alias);
        if (m.model_ftype) {
          var ft = String(m.model_ftype).split(" - ");
          for (var fi = 0; fi < ft.length; fi++) if (ft[fi]) parts.push(ft[fi]);
        }
        if (m.parameter_count != null) parts.push((m.parameter_count / 1e9).toFixed(2) + "B");
      } else if (state.provider === "strata" && data.strata) {
        var st = data.strata;
        if (st.model) parts.push(st.model);
        // 1.6 阶段二：上下文容量不再拼进模型行——服务信息栏有独立「上下文」项，
        // 避免 Strata 模式同一数字出现两次。
      }
      ovModel.textContent = parts.join(" · ");
      ovModel.title = parts.join(" · ");
      ovModel.style.display = parts.length ? "" : "none";
    }

    // 记录最近采样时刻（lastSuccessTs 用）
    state.lastUpdateTs = data.last_update || null;
    // 1.5.0 B13：使用页新鲜度 badge 随 /api/status 同步刷新（全局 status
    // 轮询任何页都在跑 -> 使用页 badge 始终最新；数据源唯一，无新增请求）
    renderUsageFreshness();

    // 服务器地址（§13 语义修复：统一显示 Server Base Address，不含 /metrics 路径。
    // 此前远程客户端读不到 /api/config（loopback-only），回退到 status.llama_server_url
    // = 完整 metrics URL，导致 Desktop 显示 127.0.0.1:9091 而 Mobile 显示
    // 127.0.0.1:9091/metrics。Base = URL 去掉 scheme + 末尾的 metrics 路径。）
    var elUrl = $("ovServerUrl");
    if (elUrl) {
      var url = (LM.settings && lastConfigUrl) || data.llama_server_url || "";
      state.serverUrlText = baseAddress(url) || "--";
      elUrl.textContent = state.serverUrlText;
    }

    // 配置状态（Config: OK / Default / Error，数据库/配置问题明确化）
    var elCfg = $("ovConfigState");
    if (elCfg) {
      var cc = data.config;
      if (cc) {
        var label = cc.has_errors ? "错误" : (cc.using_defaults ? "默认" : "正常");
        elCfg.textContent = "配置：" + label;
        elCfg.className = "stat-hint " + (label === "错误" ? "bad" : label === "默认" ? "warn" : "ok");
        elCfg.title = (cc.path || "") + "（重启后生效）";
      } else {
        elCfg.textContent = "";
      }
    }

    // 推理性能页顶部摘要（Round 5 §23-§27）：TPS 存在且为 0 -> "0 tok/s"，
    // 只有 null/缺失/离线才 "--"。离线时保留最近值并标 stale（见 freshness badge）。
    // （概览页的 TPS / 上下文 / 请求 / Slot / 模态 由 refreshOverview -> /api/overview
    //  统一驱动，此处只管性能页摘要 + 全局状态。）
    setStatValue("perfPromptTps", data.prompt_tps != null ? F.formatTps(data.prompt_tps) + " tok/s" : F.NA);
    setStatValue("perfDecodeTps", data.decode_tps != null ? F.formatTps(data.decode_tps) + " tok/s" : F.NA);
    /* 1.6 阶段四·0 与 — 语义统一：0 是真实值（空闲 Counter 差分/无请求），
       null/缺失/离线才 --；-- 且在线、窗口内有推理活动时 title 补「最后推理」，
       区分「无数据」与「当前无推理」。 */
    (function () {
      var la = (state.throughputData || {}).last_activity_ts;
      var tip = (data.server_online === true && la != null)
        ? "当前无推理活动 · 最后推理 " + F.formatHM(Math.round(la))
          + "（" + F.formatAgo(Math.max(0, Math.round(Date.now() / 1000 - la))) + "）"
        : "";
      var e1 = $("perfPromptTps"); if (e1) e1.title = data.prompt_tps == null ? tip : "";
      var e2 = $("perfDecodeTps"); if (e2) e2.title = data.decode_tps == null ? tip : "";
    })();
    renderFreshnessBadge();

    if (state.online === true && state.lastUpdateTs) state.lastSuccessTs = state.lastUpdateTs;
  }

  var lastConfigUrl = "";

  /* §13：Server Base Address 提取——去掉 scheme 与末尾的 metrics 路径
   （127.0.0.1:9091/metrics → 127.0.0.1:9091；已是 base 的原样返回）。 */
  function baseAddress(url) {
    var u = String(url || "").replace(/^https?:\/\//i, "").replace(/\/+$/, "");
    // 仅当末尾是已知 metrics 类路径时剥掉（不盲剥任意末段，避免吃掉 /v1 之类）
    u = u.replace(/\/(metrics|metrics.*)$/, "");
    return u.replace(/\/+$/, "");
  }

  /* ================= Summary（Overview 今日卡 + Usage 范围摘要；BUG-A 修复） =================
 /api/summary 现由后端计算 today 与 month（同一 local_date 来源），
 前端不再做浏览器本地月份前缀过滤。 */
  function renderSummaryCards(summary) {
    state.ovSummary = summary;
    var t = summary.today || {};
    // Round-6：概览「今日用量」6 项由 /api/overview 统一驱动（renderOvUsage）。
    // 此处仅在 overview 尚未首载时做 bootstrap 填充（同一 daily_usage 数据），
    // overview 加载后不再覆写（避免 /api/summary 与 /api/overview 互相打架）。
    if (!ovLoaded) {
      setStatValue("ovTodayLogical", F.formatTokenCount(t.logical_tokens));
      setStatValue("ovTodayCompute", F.formatTokenCount(t.compute_tokens));
      setStatValue("ovTodayPrompt", F.formatTokenCount(t.prompt_tokens));
      setStatValue("ovTodayCached", F.formatTokenCount(t.cached_tokens));
      setStatValue("ovTodayOutput", F.formatTokenCount(t.output_tokens));
    }

    // Usage 使用汇总卡（月份 key 来自 /api/summary；数字来自 /api/usage-summary）
    renderUsageSummary();
  }

  function setFullTip(id, v) {
    var el = $(id);
    if (el) el.title = F.formatTokenCountFull(v);
  }

  /* ================= 使用汇总卡（1.1.4 Round 4） =================
  数字全部来自 /api/usage-summary（服务端区间聚合：加权覆盖率/日均/峰值日），
  前端只做格式化与缺失日语义标注，不做浏览器时区窗口计算。 */
  function rangeLabel() {
    var meta = state.dailyRangeMeta, mode = state.dailyRangeMode;
    if (mode === 'custom' && state.customRange) {
      return state.customRange.start_date + ' ~ ' + state.customRange.end_date;
    }
    if (mode === 'today') {
      var hhmm = meta && meta.server_now_hhmm;
      return '今天' + (hhmm ? ' · 截至 ' + hhmm : '');
    }
    if (mode === 'month') {
      var mk = state.ovSummary && state.ovSummary.month_key;
      return mk ? '本月（' + mk + '）' : '本月';
    }
    if (mode === 'all') return '全部';
    if (mode === '7d') return '近 7 天';
    if (mode === '30d') return '近 30 天';
    return '所选范围';
  }

  function renderUsageSummary() {
    /* 1.7 任务书 :73：区间标题栏"近 7 天 · 2 天有数据"——范围名与有数据天数
       合并为标题栏；连接状态/更新时间/区间完整性在标题栏右侧独立标注。 */
    var titleEl = $("usageRangeTitle");
    if (titleEl) {
      titleEl.textContent = rangeLabel() +
        (state.dailyData.length ? ' · ' + state.dailyData.length + ' 天有数据' : ' · 无数据');
    }
    var s = state.usageSummary;
    if (!s) return;
    var t = s.totals || {};
    setStatValue('sumHeroLogical', F.formatTokenCount(t.logical_tokens));
    setStatValue('sumHeroCompute', F.formatTokenCount(t.compute_tokens));
    setFullTip('sumHeroLogical', t.logical_tokens);
    setFullTip('sumHeroCompute', t.compute_tokens);
    setStatValue('sumPrompt', F.formatTokenCount(t.prompt_tokens));
    setStatValue('sumCached', F.formatTokenCount(t.cached_tokens));
    setStatValue('sumOutput', F.formatTokenCount(t.output_tokens));
    setStatValue('sumReuseRate', s.cache_reuse_rate_percent != null
      ? F.formatPercent(s.cache_reuse_rate_percent) : F.NA);
    // Token 构成条（6–8px 堆叠；总长 0 时不渲染分段；1.7：图例删除，段 title 提示精确值）
    var track = sumCompTrack;
    if (track) {
      var total = (t.prompt_tokens || 0) + (t.cached_tokens || 0) + (t.output_tokens || 0);
      track.innerHTML = '';
      if (total > 0) {
        var parts = [[t.prompt_tokens || 0, 'prompt', '输入 Token'],
                     [t.cached_tokens || 0, 'cached', '缓存复用 Token'],
                     [t.output_tokens || 0, 'output', '输出 Token']];
        parts.forEach(function (pt) {
          if (!pt[0]) return;
          var i = document.createElement('i');
          i.className = pt[1];
          i.style.width = (pt[0] / total * 100).toFixed(3) + '%';
          i.title = pt[2] + ' ' + F.formatTokenCountFull(pt[0]) +
            '（' + F.formatPercent(pt[0] / total * 100) + '）';
          track.appendChild(i);
        });
      }
    }
    // 区间完整性（标题栏第三标注；按时间窗加权，非逐日算术平均）
    var covItem = $("urtCoverage");
    if (covItem) {
      if (s.coverage_percent != null) {
        covItem.hidden = false;
        covItem.textContent = '区间完整性：' + F.formatPercent(s.coverage_percent);
      } else { covItem.hidden = true; }
    }
    // 日均与峰值（置于图表旁，1.7 任务书 :76）；日均分母（有效数据天数）明写
    var avgEl = sumDailyAvg;
    if (avgEl) {
      if (s.daily_avg_logical != null) {
        avgEl.textContent = F.formatTokenCount(s.daily_avg_logical) + ' / 天';
        avgEl.title = 'Token 总量 ' + F.formatTokenCountFull(t.logical_tokens) +
          ' ÷ 有效数据 ' + s.valid_days + ' 天';
        var avgSub = $("sumDailyAvgSub");
        if (avgSub) avgSub.textContent = '÷ 有效数据 ' + (s.valid_days != null ? s.valid_days : '--') + ' 天';
      } else {
        avgEl.textContent = F.NA; avgEl.title = '';
        var avgSub0 = $("sumDailyAvgSub");
        if (avgSub0) avgSub0.textContent = '';
      }
    }
    var peakEl = sumPeakDay;
    if (peakEl) {
      if (s.peak_day && s.peak_day.logical_tokens > 0) {
        peakEl.textContent = s.peak_day.date.slice(5) + ' · ' + F.formatTokenCount(s.peak_day.logical_tokens);
        peakEl.title = s.peak_day.date + '（' + F.formatTokenCountFull(s.peak_day.logical_tokens) + '）';
      } else { peakEl.textContent = F.NA; peakEl.title = ''; }
    }
    // 缺口/可能损失并入独立说明行（1.7 任务书 :76）；点击跳监控历史
    var gapBtn = $("usageGapNote");
    if (gapBtn) {
      gapBtn.textContent = s.gap_seconds > 0
        ? '缺口 ' + F.formatDuration(s.gap_seconds) + (s.gap_count ? ' · ' + s.gap_count + ' 段' : '')
        : '无缺口';
      gapBtn.classList.toggle('warn', !!(s.gap_seconds > 0));
    }
    var lossNote = $("usageLossNote");
    if (lossNote) lossNote.hidden = !s.possible_token_loss;
    // 1.7 任务书 :75：缓存复用率高（≥30%）时显示"全部 / 仅计算"切换
    syncChartModeToggle();
  }

  /* 1.7 任务书 :75："全部 / 仅计算"图表口径切换——缓存复用率 ≥30% 才显示
     （缓存块大时会掩盖输出量变化）。模式存 state.usageChartMode，供
     charts.renderUsageChart/HourlyChart 使用；低于阈值隐藏并复位 all。 */
  var USAGE_CHART_MODE_THRESHOLD = 30;
  function syncChartModeToggle() {
    var segEl = $("usageChartMode");
    if (!segEl) return;
    var s = state.usageSummary;
    var rr = s && s.cache_reuse_rate_percent;
    var show = rr != null && rr >= USAGE_CHART_MODE_THRESHOLD;
    if (show) {
      if (segEl.hidden) {
        segEl.hidden = false;
        if (!usageChartModeSeg) {
          usageChartModeSeg = ui.segmented(segEl, [
            { value: "all", label: "全部" },
            { value: "compute", label: "仅计算" },
          ], state.usageChartMode || "all", function (v) {
            state.usageChartMode = v;
            renderUsageTrend();
          });
        }
      } else if (usageChartModeSeg) {
        usageChartModeSeg.set(state.usageChartMode || "all");
      }
    } else {
      if (!segEl.hidden) segEl.hidden = true;
      if (state.usageChartMode !== "all") {
        state.usageChartMode = "all";
        if (usageChartModeSeg) usageChartModeSeg.set("all");
        renderUsageTrend();
      }
    }
  }

  function usageSummaryQuery() {
    var base = '/api/usage-summary';
    switch (state.dailyRangeMode) {
      case 'today': return base + '?days=1';
      case '7d': return base + '?days=7';
      case '30d': return base + '?days=30';
      case 'month': return base + '?month=true';
      case 'custom':
        if (state.customRange) return base + '?start_date=' + state.customRange.start_date +
          '&end_date=' + state.customRange.end_date;
        return base + '?days=7';
      case 'all':
      default: return base + '?all=true';
    }
  }

  function refreshUsageSummary() {
    if (!_usageSummaryReqGuard) _usageSummaryReqGuard = charts.createReqGuard();
    var seq = _usageSummaryReqGuard.next();
    return api.get(usageSummaryQuery())
      .then(function (d) {
        if (!_usageSummaryReqGuard.isCurrent(seq)) return; // §3：范围已切换，过期响应丢弃
        state.usageSummary = d;
        /* 1.6 风险3：badge 必须证明本次请求成功——全局 status 正常不代表
           图表请求成功（超时/5xx），记录请求级成败供 renderUsageFreshness */
        state.usageFresh = { ok: true, failedAt: null };
        renderUsageSummary();
        renderUsageFreshness();
      })
      .catch(function (e) {
        if (!_usageSummaryReqGuard.isCurrent(seq)) return; // §3：过期失败不标记
        console.warn('usage summary failed:', e.message || e);
        state.usageFresh = { ok: false, failedAt: Date.now() / 1000 };
        renderUsageFreshness();
      });
  }

  /* ================= Runtime（Performance 页 + Overview 摘要） =================
   Round 5：运行时状态 Section 重定义——不再重复顶部「处理中/等待请求」，
   展示更技术性指标：活跃/总 Slot、平均忙碌 Slot / Decode、当前序列长度、
   最大观测序列长度、上下文窗口上限。KV Cache 使用率（无真实数据源）从主布局移除。 */
  function applyRuntime(d) {
    // 平均忙碌 Slot / Decode（gauge；null=服务器未提供该指标 -> --；0=真实 0）
    setStatValue("rtBusySlots", d.busy_slots == null ? F.NA :
      Number(d.busy_slots).toFixed(2));
    // 最大观测序列长度（n_tokens_max，历史观测最大值，非当前上下文）
    setStatValue("rtTokenMax", F.formatTokenCount(d.n_tokens_max));
    // 上下文窗口上限（/props n_ctx；runtime 未报告时回退模型配置 context_size）
    // 1.3.7 S4：Strata 后端再回退 /api/strata/live model.context_window——
    // 否则 runtime 轮询每轮重置 NA 后与低频 strataLive 填充竞态，常显 "--"
    var ctxMax = d.context_max != null ? d.context_max
      : (state.slotsData && state.slotsData.slots && state.slotsData.slots.length
         && state.slotsData.slots[0].n_ctx != null ? state.slotsData.slots[0].n_ctx : null);
    if (ctxMax == null && state.provider === "strata" && state.strataLive
        && state.strataLive.model
        && state.strataLive.model.context_window != null) {
      ctxMax = state.strataLive.model.context_window;
    }
    setStatValue("rtContextMax", ctxMax != null ? F.formatTokenCount(ctxMax) : F.NA);
    // 顶部摘要条：处理中 / 等待中 请求（0 为真实值）
    setStatValue("perfProcessing", d.requests_processing == null ? F.NA : F.formatInt(d.requests_processing));
    setStatValue("perfQueued", d.requests_deferred == null ? F.NA : F.formatInt(d.requests_deferred));
    // 活跃 Slot（来自 /slots is_processing 统计，见 renderActiveSlots；此处兜底）
    renderActiveSlots();
    renderCurrentSequence();
    // 1.1.4：记录 MTP 能力位（/api/runtime capabilities.mtp）——
    // Overview「Draft Token 接受率」三态需要它（未启用 / 启用暂无样本 / 百分比）。
    state.mtpCapable = !!(d.capabilities && d.capabilities.mtp);
    if (state.mtp) renderOvMtpRate();
  }

  /* 活跃 Slot 统计（§17：从 /slots is_processing 计数，不用 n_busy_slots_per_decode）。
   顶部摘要 + 运行时「活跃/总 Slot」共用。返回 {active, total} 或 null（无 slot 数据）。 */
  function activeSlotStats() {
    var slots = state.slotsData && state.slotsData.slots;
    if (!slots || !slots.length) return null;
    var active = 0;
    for (var i = 0; i < slots.length; i++) if (slots[i].is_processing) active++;
    return { active: active, total: slots.length };
  }

  function renderActiveSlots() {
    // 1.3.0：Strata 模式下活跃 Slot 由 refreshStrataLive 填充（避免覆盖）
    if (state.provider === "strata") return;
    var st = activeSlotStats();
    var text = st ? st.active + " / " + st.total : F.NA;
    setStatValue("perfActiveSlots", text);
    // 1.6 步骤三：「活跃/总 Slot」仅顶部 KPI 一处展示（rtSlots 卡已移除，§22 单一数据源）。
  }

  /* 1.6.0 问题6：Strata 活跃 Slot——与 activeSlotStats 同口径（/slots
     is_processing 计数 / 总 Slot 数）。不读 live.running：活跃请求
     （Telemetry work.active，含 Slot 外请求）由 perfProcessing、排队由
     perfQueued、并发配置由 stConcurrency 各自承载——四口径各归其位。
     slots 空/无数据返回 null（调用方显 F.NA，不保留上一轮旧值）。 */
  function _strataActiveSlots(d) {
    var slots = d && d.slots;
    if (!slots || !slots.length) return null;
    var active = 0;
    for (var i = 0; i < slots.length; i++) if (slots[i].is_processing) active++;
    return active + " / " + slots.length;
  }

  /* 当前序列长度（§66/§133：所有活跃 Slot 的 n_prompt_tokens + n_decoded 最大值；
   无活跃 Slot -> "空闲"，不显示 --）。含上下文占用进度条（§77）。 */
  /* §12-④：最大序列 Slot 与同 Slot 窗口上限（分子分母同源）。
     空闲 Slot 排首位也不污染分母（旧版取第一个非空 n_ctx →
     128K/4K·100% 假象，应 128K/1M·12.5%）。全空闲/无 slots → null。
     纯函数导出仅供 check_frontend。 */
  function _slotMaxSeq(slots) {
    var maxSeq = null, ctxMax = null, anyActive = false, partial = false;
    for (var i = 0; i < (slots || []).length; i++) {
      var s = slots[i];
      if (!s || !s.is_processing) continue;
      anyActive = true;
      // §12-R2 ①：Prompt/Decoded 同缺 → 无可靠 seq，跳过（不计 0，根除
      // 0/1M·0% 假象）；缺其一 → 已知部分求和（partial）。
      if (s.n_prompt_tokens == null && s.n_decoded == null) continue;
      var seq = 0;
      if (s.n_prompt_tokens != null) seq += s.n_prompt_tokens;
      if (s.n_decoded != null) seq += s.n_decoded; // §12-⑤：后端规范化顶层字段
      var slotPartial = (s.n_prompt_tokens == null || s.n_decoded == null);
      if (maxSeq == null || seq > maxSeq) {
        maxSeq = seq;
        ctxMax = s.n_ctx != null ? s.n_ctx : null;
        partial = slotPartial;
      }
    }
    if (maxSeq == null) {
      // §12-R2 ⑤：有活跃 Slot 但全部缺可靠 seq → unknown（区别于空闲）
      return anyActive ? { seq: null, ctx: null, unknown: true, partial: false } : null;
    }
    return { seq: maxSeq, ctx: ctxMax, partial: partial, unknown: false };
  }

  /* §12-③：概览上下文显示视图（纯函数导出仅供 check_frontend）——
     pct/阈值统一 F.ctxPercent/F.ctxLevel（85/95）；显示文本 floor
     （formatCtxPct：99.99% 而非 toFixed 舍入的 100.0%）；Tooltip
     精确整数+剩余；仅 used>=limit 才显满载。 */
  function _ovContextView(cc) {
    if (cc && cc.display === "busy") {
      return {
        display: "busy",
        text: (cc.busy_slots == null ? F.NA : String(cc.busy_slots)) +
          " / " + (cc.total_slots != null ? String(cc.total_slots) : F.NA) + " Slot",
        title: "忙碌 Slot / 总 Slot（无可靠上下文占用数据）",
        pctText: "", barWidth: "0%", dataLevel: "low", sub: "", subHidden: true,
      };
    }
    if (!cc || cc.display !== "usage" || !cc.limit) {
      return { display: "na", text: F.NA, title: "", pctText: "",
               barWidth: "0%", dataLevel: "low", sub: "", subHidden: true };
    }
    var pct = F.ctxPercent(cc.used, cc.limit);
    var lvl = F.ctxLevel(pct);
    var remaining = cc.limit - cc.used;
    var pctText = F.formatCtxPct(cc.used, cc.limit);
    return {
      display: "usage",
      text: F.formatTokenCount(cc.used) + " / " + F.formatTokenCount(cc.limit),
      title: "精确值：" + String(cc.used) + " / " + String(cc.limit) + " Token" +
        (remaining >= 0 ? "（剩余 " + String(remaining) + "）" : "") +
        " · " + pctText,
      pctText: pctText,
      barWidth: (pctText === F.NA || pctText == null || pctText === "") ? "0%" : pctText,
      dataLevel: lvl === "crit" ? "high" : (lvl === "warn" ? "mid" : "low"),
      sub: "使用率 " + pctText,
      subHidden: false,
    };
  }

  /* §12-③ 验收钩子：check_frontend 注入 Slot 数据并实际执行渲染函数。 */
  function _setCtxTestState(provider, slotsData) {
    state.provider = provider;
    state.slotsData = slotsData;
  }

  function renderCurrentSequence() {
    // 1.3.0：llama.cpp 专属（Strata 模式下隐藏，且不由 slots 数据驱动）
    if (state.provider === "strata") return;
    var el = $("rtCurrentSeq");
    var bar = $("rtCurrentCtxBar");
    var hint = $("rtCurrentCtxHint");
    if (!el) return;
    var slots = state.slotsData && state.slotsData.slots;
    // §12-④：分子分母同 Slot（_slotMaxSeq 纯函数）
    var _m = _slotMaxSeq(slots);
    var maxSeq = _m ? _m.seq : null;
    var ctxMax = _m ? _m.ctx : null;
    if (maxSeq == null) {
      // §12-R2 ⑤：六态——空闲（无活跃 Slot）vs 未知（活跃但 Prompt/Decoded 同缺）
      if (_m && _m.unknown) {
        el.textContent = F.NA;
        el.classList.add("dim");
        el.title = "无可靠上下文占用数据（Slot 活跃但 Prompt/Decoded 同缺）";
      } else {
        el.textContent = "空闲";
        el.classList.remove("dim");
        el.title = "";
      }
      if (bar) bar.hidden = true;
      if (hint) hint.textContent = "";
      return;
    }
    el.textContent = F.formatTokenCount(maxSeq);
    el.classList.remove("dim");
    if (bar && ctxMax && ctxMax > 0) {
      // §12-⑥：pct/warn/crit 统一 formatters 纯函数（单一阈值来源）
      var pct = F.ctxPercent(maxSeq, ctxMax);
      var lvl = F.ctxLevel(pct);
      var bp = F.ctxPctFloor(maxSeq, ctxMax);  // §12-R2 ⑤：floor（未满载不得 100.00%）
      bar.hidden = false;
      bar.style.setProperty("--ctx-pct",
        (bp === F.NA || bp == null ? 0 : bp).toFixed(2) + "%");
      bar.classList.toggle("warn", lvl === "warn");
      bar.classList.toggle("crit", lvl === "crit");
      if (hint) hint.textContent = F.formatTokenCount(maxSeq) + " / " + F.formatTokenCount(ctxMax) +
        " · " + F.formatCtxPct(maxSeq, ctxMax); // §12-③：floor 显示（99.99% 非 100.0%）
      el.title = "精确值：" + String(maxSeq) + " / " + String(ctxMax) + " Token（剩余 " +
        String(Math.max(0, ctxMax - maxSeq)) + "）· " + F.formatCtxPct(maxSeq, ctxMax) +
        (_m && _m.partial ? "（部分字段缺失，显示已知部分）" : "");
    } else {
      // §12-R2 ④：有效序列 → 上限缺失/无效 → 清除上轮进度条/Tooltip/颜色/剩余
      if (bar) {
        bar.hidden = true;
        bar.classList.remove("warn");
        bar.classList.remove("crit");
      }
      el.title = "";
      if (hint) hint.textContent = "";
    }
  }

  /* ================= Data Quality（Overview 摘要 + History 页；UI-010 并行） ================= */

  /* 1.1.4 精修（§50-§55）：缺口/损耗/WAL 文案 —— 纯函数，便于单测。
     - 缺口值：0 -> "0"；N -> "N 个"。
     - 损耗：0 个可能丢失 -> "未发现 Token 丢失"；>0 -> "N 个可能存在 Token 丢失"。
     - WAL：已启用 / 未启用（不再出现 "WAL ·" 残缺）。 */
  function dqWording() {
    function gapValueText(gapCount) {
      var n = Number(gapCount) || 0;
      return n === 0 ? "0" : n + " 个";
    }
    function lossHintText(lossCount) {
      var n = Number(lossCount) || 0;
      return n === 0 ? "未发现 Token 丢失" : n + " 个可能存在 Token 丢失";
    }
    // 今日可能丢失 Token 的缺口数（recent_gaps 取起于今天的条目）
    function todayLossGapCount(q) {
      var now = new Date();
      var start = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
      var arr = (q && q.recent_gaps) || [];
      var n = 0;
      for (var i = 0; i < arr.length; i++) {
        if (arr[i] && arr[i].possible_token_loss &&
            new Date(Number(arr[i].start) * 1000).getTime() >= start) n++;
      }
      return n;
    }
    function walText(h) {
      if (!h) return "";
      if (h.journal_mode) return h.journal_mode.toLowerCase() === "wal" ? "WAL 已启用" : "WAL 未启用";
      return "WAL 未启用";
    }
    return {
      gapValueText: gapValueText,
      lossHintText: lossHintText,
      todayLossGapCount: todayLossGapCount,
      walText: walText
    };
  }
  var DQ = dqWording();

  function renderDataQuality() {
    var q = state.quality, h = state.health;
    if (!q && !h) return;
    // Round-6：概览「监测完整性」5 项由 /api/overview 统一驱动（renderOvIntegrity）。
    // 此处仅在 overview 尚未首载时做 bootstrap 填充（同一 data-quality 数据）。
    if (!ovLoaded) {
    // 数值元素只叠加语义色 tone，保留字号类（mid 22px），
    // 此前整段覆写 className 会把字号类吞掉退化成 12px hint
    if (h) {
      var dbEl = $("dqDb");
      if (dbEl) {
        var tone = h.database === "healthy" ? "ok" : h.database === "warning" ? "warn" : "bad";
        dbEl.textContent = dbStatusLabel(h.database);  // UX-1111-007：中文化
        dbEl.className = "stat-value mid " + tone;
      }
      var hint = $("dqDbHint");
      if (hint) {
        // 1.1.4 精修 §53/§110：WAL 已启用 / WAL 未启用（不再出现 "WAL ·" 残缺）
        var wal = DQ.walText(h);
        hint.textContent = (h.database_detail && h.database_detail !== "normal"
          ? h.database_detail + " · " : "") + wal;
        if (h.application === "degraded") hint.textContent += " · 保护模式（只读）";
      }
    }
    if (q) {
      var t = q.today || {};
      var covEl = $("dqCoverage");
      if (covEl) {
        var cov = t.monitoring_coverage_percent;
        covEl.textContent = cov == null ? F.NA : F.formatPercent(cov);
        covEl.className = "stat-value mid" + (cov == null ? "" : " " + (cov >= 99.9 ? "ok" : cov >= 95 ? "warn" : "bad"));
      }
      var gapsEl = $("dqGapsToday");
      if (gapsEl) {
        var gc = t.gap_count || 0;
        gapsEl.textContent = DQ.gapValueText(gc); // "0" | "N 个"（§50/§52）
        // §55：coverage 正常 + 少量缺口（无 Token 丢失）-> 轻微 warn；
        // 存在可能 Token 丢失 -> bad；0 缺口 -> ok。
        gapsEl.className = "stat-value mid " + (gc === 0 ? "ok" : t.possible_token_loss ? "bad" : "warn");
      }
      var lossEl = $("dqLossToday");
      if (lossEl) {
        var lossCount = DQ.todayLossGapCount(q);
        // §88/§162：hint 挂在「今日采集缺口」项下，先描述缺口——
        // 0 缺口 -> "未发现采集缺口"；有缺口 -> 描述可能 Token 丢失。
        lossEl.textContent = gc === 0 ? "未发现采集缺口" : DQ.lossHintText(lossCount);
        lossEl.className = "stat-hint " + (gc === 0 ? "" : lossCount > 0 ? "bad" : "");
      }
    }
    } // !ovLoaded（概览 dq* 元素的 bootstrap 填充）
    // 历史页 Summary 的"最后采样 / 持续缺口"复用同一 open_gap（Range 无关，§191-196）
    // ——历史页元素（iqOpenGap 等）不受 overview 接管影响，始终更新。
    if (q) {
      var _ot = q.open_gap ? "持续缺口，始于 " + F.formatDateTime(q.open_gap.start) +
        (q.open_gap.reason ? "（" + (GAP_REASON_LABELS[q.open_gap.reason] || q.open_gap.reason) + "）" : "") +
        "，进行中" : "";
      var hqEl = $("iqOpenGap");
      if (hqEl) { hqEl.textContent = _ot; hqEl.style.display = _ot ? "" : "none"; }
      if (h && h.last_valid_sample_seconds_ago != null) {
        state._lastSampleAgo = h.last_valid_sample_seconds_ago;
        renderHistoryLastSample();
      }
    }
  }

  var GAP_REASON_LABELS = {
    server_offline: "llama.cpp 服务不可达",
    monitor_restart: "TokenMonitor 重启",
    system_pause_or_sleep: "系统休眠",
    invalid_metrics: "采集超时 / 异常",
    unknown: "原因未确定",
  };
  // Round-5：来源 = 哪个数据源采样缺失（llama.cpp/Strata/GPU/系统/TokenMonitor），弃"GPU 采集"式写法（§93-96）
  var GAP_SOURCE_LABELS = { llama: "llama.cpp", strata: "Strata", gpu: "GPU", system: "系统", application: "TokenMonitor" };
  // AUDIT-1.1.1 UX-1111-007：数据库状态 raw 值（healthy/warning/unavailable…）
  // 中文化显示；未知值回退 raw，绝不显示空白。
  var DB_STATUS_LABELS = {
    healthy: "健康",
    warning: "警告",
    degraded: "降级（保护模式）",
    unavailable: "不可用",
  };
  function dbStatusLabel(s) { return s ? (DB_STATUS_LABELS[s] || s) : "--"; }

  // AUDIT-1.1.1 BUG-1111-002：HTML 属性转义（用于 title='…' 这类单引号包裹的属性值）。
  // 此前各处只转义 & < "，缺 ' ——details/reason 含单引号时 title 属性提前闭合，
  // 后续属性错位（tooltip 残缺 / class 被吞）。这里统一 5 字符转义并集中定义，
  // 供事件表与缺口表共用（此前事件表在循环内重复定义、缺口表干脆未转义）。
  function escAttr(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }
  function escText(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
  }

  /* ============================================================
   Round-5 History 页（监控历史）：全局时间范围 + 6 项 Summary +
   完整性趋势（点击筛缺口）+ 采集缺口（筛选/分页/inline 展开）+
   监控事件（Presentation Layer/筛选/搜索/Timeline）+ 4 项导出。
   ============================================================ */
  // 时间范围 -> 查询参数字符串（custom 用 start_date/end_date，其余用 preset）
  function historyRangeParams() {
    if (state.historyRange === "custom" && state.historyCustom) {
      return "start_date=" + state.historyCustom.start_date +
             "&end_date=" + state.historyCustom.end_date;
    }
    return "preset=" + (state.historyRange || "7d");
  }
  function historyRangeLabel() {
    if (state.historyRange === "custom" && state.historyCustom)
      return state.historyCustom.start_date + " ~ " + state.historyCustom.end_date;
    return { "24h": "近 24 小时", "7d": "近 7 天", "30d": "近 30 天", "all": "全部" }[state.historyRange] || "近 7 天";
  }
  // 1.6 步骤三：历史页顶部「筛选范围 + 受影响时长」（任务书：顶部显示筛选范围与受影响时长）。
  // 预设范围的标签即受影响时长；自定义范围给具体日期与天数；「全部」= 自监测开始。
  function updateHistoryRangeSummary() {
    var el = $("historyRangeSummary");
    if (!el) return;
    var label = historyRangeLabel();
    var span = "";
    if (state.historyRange === "custom" && state.historyCustom) {
      var s = state.historyCustom.start_date, e = state.historyCustom.end_date;
      var days = Math.round((new Date(e) - new Date(s)) / 86400000) + 1;
      span = days + " 天（" + s + " ~ " + e + "）";
    } else if (state.historyRange === "all") {
      span = "自监测开始";
    } else if (state.historyRange === "24h") {
      span = "24 小时";
    } else if (state.historyRange === "7d") {
      span = "7 天";
    } else if (state.historyRange === "30d") {
      span = "30 天";
    }
    el.textContent = span ? "筛选范围：" + label + " · 受影响时长 " + span : "筛选范围：" + label;
  }
  // 当前时间是否跨日（09:29:41 → 09:29:48 同秒级；跨日 09-29 23:59:58 → 09-30 00:00:12）
  function gapTimeCell(g) {
    var s = g.start, e = g.end;
    if (!s) return "--";
    var ds = new Date(s * 1000), de = e ? new Date(e * 1000) : null;
    function hhmmss(d) { return F.pad2(d.getHours()) + ":" + F.pad2(d.getMinutes()) + ":" + F.pad2(d.getSeconds()); }
    function mmdd(d) { return F.pad2(d.getMonth() + 1) + "-" + F.pad2(d.getDate()); }
    var now = new Date();
    function sameDay(a, b) { return a.getFullYear() === b.getFullYear() && a.getMonth() === b.getMonth() && a.getDate() === b.getDate(); }
    var primary;
    if (de && sameDay(ds, de)) {
      // 同一天：当前日只显示 HH:MM:SS；非当前日显示 MM-DD HH:MM（§224-228）
      primary = sameDay(ds, now)
        ? hhmmss(ds) + " → " + hhmmss(de)
        : mmdd(ds) + " " + F.pad2(ds.getHours()) + ":" + F.pad2(ds.getMinutes()) + " → " + F.pad2(de.getHours()) + ":" + F.pad2(de.getMinutes());
    } else {
      primary = mmdd(ds) + " " + F.pad2(ds.getHours()) + ":" + F.pad2(ds.getMinutes()) + ":" + F.pad2(ds.getSeconds()) +
        " → " + (de ? mmdd(de) + " " + F.pad2(de.getHours()) + ":" + F.pad2(de.getMinutes()) + ":" + F.pad2(de.getSeconds()) : "进行中");
    }
    var full = F.formatDateTime(s) + (de ? " → " + F.formatDateTime(e) : "（进行中）");
    return { primary: primary, full: full, isToday: sameDay(ds, now) };
  }
  function renderHistoryLastSample() {
    var el = $("iqLastSample"), hint = $("iqLastSampleHint");
    if (!el) return;
    var q = state.historySummary;
    var age = (q && q.last_sample_seconds_ago != null) ? q.last_sample_seconds_ago : state._lastSampleAgo;
    var poll = state.pollIntervalSec || 2;
    if (age == null) { el.textContent = "--"; el.className = "stat-value small"; if (hint) hint.textContent = ""; return; }
    // 1.5.0 C8：阈值收敛 LM.fresh（delayed/stale == 原 age > poll*3，显示分档不变）
    var freshSt = fresh.state(age * 1000, poll);
    var stale = freshSt === "delayed" || freshSt === "stale";
    var nowTs = (q && q.server_now) ? q.server_now : (Date.now() / 1000);
    var abs = F.formatDateTime(nowTs - age);
    if (age < 5) { el.textContent = "刚刚"; el.className = "stat-value small ok"; }
    else if (!stale) { el.textContent = F.formatAgo(age); el.className = "stat-value small ok"; }
    else if (age < 60) { el.textContent = "采集已延迟 " + Math.round(age) + " 秒前"; el.className = "stat-value small warn"; }
    else { el.textContent = "采集已停止"; el.className = "stat-value small bad"; }
    if (hint) hint.textContent = "最后采样 " + abs + (stale ? " · 数据已过期" : "");
  }
  // 6 项 Summary 渲染（§30-35；数据库状态/最后采样不受 Range 影响）
  function renderHistorySummary() {
    var q = state.historySummary;
    // 数据库状态（来自 /api/health 的 schema_status 4 态，§240-262）
    var h = state.health || {};
    var dbEl = $("iqDb"), dbHint = $("iqDbHint");
    if (dbEl) {
      var st = h.schema_status || "normal";
      var dbMap = {
        normal: ["正常", "ok"], readonly_compat: ["只读兼容模式", "warn"],
        readonly: ["只读", "warn"], abnormal: ["异常", "bad"],
      };
      var m = dbMap[st] || ["--", ""];
      dbEl.textContent = m[0]; dbEl.className = "stat-value small " + m[1];
      if (dbHint) {
        if (st === "readonly_compat") {
          dbHint.textContent = "Schema v" + h.db_schema_version + " · 当前版本支持至 v" + h.app_schema_version;
          dbHint.className = "stat-hint warn";
          var b = $("historySchemaBanner");
          if (b) {
            b.hidden = false; b.className = "schema-banner amber";
            b.innerHTML = "<span class='sb-icon'></span><span>数据库由更新版本的 TokenMonitor 创建。当前版本仅以只读方式打开，不会修改或降级数据库。（Schema v" +
              escText(h.db_schema_version) + " · 当前版本支持至 v" + escText(h.app_schema_version) + "）</span>";
            var ic = b.querySelector(".sb-icon"); if (ic && LM.icons) ic.innerHTML = LM.icons.get("warning");
          }
        } else if (st === "abnormal") {
          dbHint.textContent = h.database_detail || "数据库状态异常"; dbHint.className = "stat-hint bad";
          var b2 = $("historySchemaBanner");
          if (b2) { b2.hidden = false; b2.className = "schema-banner red"; b2.innerHTML = "<span class='sb-icon'></span><span>" +
            escText(h.database_detail || "数据库状态异常") + "。历史数据以只读方式展示。</span>";
            var ic2 = b2.querySelector(".sb-icon"); if (ic2 && LM.icons) ic2.innerHTML = LM.icons.get("error"); }
        } else {
          dbHint.textContent = "WAL " + (h.journal_mode === "wal" ? "已启用" : "未启用"); dbHint.className = "stat-hint";
          var b3 = $("historySchemaBanner"); if (b3) b3.hidden = true;
        }
      }
    }
    if (!q) return;
    // 采集覆盖率（范围内 Σ有效/Σ预期，§52-54）
    var covEl = $("iqCoverage"), covHint = $("iqCoverageHint");
    if (covEl) {
      if (q.coverage_percent == null) { covEl.textContent = F.NA; covEl.className = "stat-value mid"; }
      else { covEl.textContent = F.formatPercent(q.coverage_percent, 1); covEl.className = "stat-value mid " + (q.coverage_percent >= 99.9 ? "ok" : q.coverage_percent >= 95 ? "warn" : "bad"); }
      if (covHint) covHint.textContent = "";
    }
    // 范围内缺口（累计 + 时间归属不确定）
    var gapEl = $("iqGaps"), gapHint = $("iqGapsHint");
    if (gapEl) {
      gapEl.textContent = (q.gap_count_range || 0) + " 个";
      gapEl.className = "stat-value mid " + (q.gap_count_range === 0 ? "ok" : q.lost_count > 0 ? "bad" : "warn");
      if (gapHint) gapHint.textContent = "累计 " + (q.gap_count_total || 0) + " 个 · 范围缺口 " + F.formatDuration(q.total_gap_seconds_range || 0);
    }
    // Token 数据风险（§105-113；backend 2 bool -> 无已知风险/存在风险）
    var riskEl = $("iqRisk"), riskHint = $("iqRiskHint");
    if (riskEl) {
      if ((q.lost_count || 0) > 0) { riskEl.textContent = "存在风险"; riskEl.className = "stat-value small warn"; }
      else { riskEl.textContent = "无已知风险"; riskEl.className = "stat-value small ok"; }
      if (riskHint) {
        var parts = [];
        if (q.lost_count > 0) parts.push(q.lost_count + " 个缺口可能造成 Token 丢失");
        if (q.time_uncertain_count > 0) parts.push(q.time_uncertain_count + " 个时间归属不确定");
        riskHint.textContent = parts.length ? parts.join(" · ") : "";
        riskHint.className = "stat-hint" + ((q.lost_count || 0) > 0 ? " warn" : "");
      }
    }
    // 最后采样（Range 无关，§191-196）
    renderHistoryLastSample();
    // 监测开始时间
    var msEl = $("iqMonitorStart");
    if (msEl) msEl.textContent = q.monitoring_start_ts ? F.formatDateTime(q.monitoring_start_ts) : F.NA;
  }
  // 完整性趋势
  function renderHistoryTrend() {
    var t = state.historyTrend;
    var pts = (t && t.points) || [];
    charts.renderIntegrityTrend("historyTrendBox", "chartHistoryTrend", pts);
    var hint = $("trendGranHint");
    if (hint) {
      var gran = { hour: "按小时", day: "按日", week: "按周", month: "按月" }[t && t.bucket] || "";
      hint.textContent = "采集覆盖率 · " + gran;
    }
    // 点击趋势 -> 把缺口 Section 筛到对应桶 + scrollIntoView（§81-83，不弹 modal）。
    // 用容器 DOM click（非 ECharts 符号命中）：点击绘图区**任意位置**都能映射到最近桶，
    // 比 ECharts series 点击（需精确命中 4px 圆点）更稳。每次读最新 state.historyTrend.points，
    // 避免 Range 切换后闭包捕获旧 pts。
    var trendBoxEl = $("chartHistoryTrend");
    if (trendBoxEl && !trendBoxEl.__boundTrend) {
      trendBoxEl.__boundTrend = true;
      trendBoxEl.addEventListener("click", function (ev) {
        try {
          var ch = charts.chart("chartHistoryTrend");
          if (!ch) return;
          var rect = trendBoxEl.getBoundingClientRect();
          var px = [ev.clientX - rect.left, ev.clientY - rect.top];
          // seriesIndex 反解返回 [桶序号(分数, 已扣除网格边距), y值]；xAxisIndex 对 category 轴返回 null
          var val = ch.convertFromPixel({ seriesIndex: 0 }, px);
          var x = Array.isArray(val) ? val[0] : val;
          if (typeof x !== "number" || isNaN(x)) return;
          var all = (state.historyTrend && state.historyTrend.points) || [];
          if (!all.length) return;
          var idx = Math.round(x);
          // 仅当点击落在绘图区内（桶序号在 [-0.5, length-0.5]）
          if (idx >= 0 && idx < all.length && x >= -0.5 && x <= all.length - 0.5 && all[idx]) {
            onTrendBucketClick(all[idx]);
          }
        } catch (e) { /* 坐标换算异常不阻断其它交互 */ }
      });
    }
  }
  function onTrendBucketClick(pt) {
    // 趋势点击 → 把缺口筛选到该桶（§81-83）+ 滚动到缺口 Section。
    // 再次点击同一桶 = 取消筛选（切回全范围）。
    if (pt && pt.ts && pt.ts_end) {
      if (state.histGapBucket && state.histGapBucket.start === pt.ts && state.histGapBucket.end === pt.ts_end) {
        state.histGapBucket = null;
      } else {
        state.histGapBucket = { start: pt.ts, end: pt.ts_end };
      }
    }
    refreshHistoryGaps(true);
    var sec = $("gapsSection");
    if (sec) sec.scrollIntoView({ behavior: "smooth", block: "start" });
  }

  // ---- 采集缺口：拉取（Range + 来源 + 风险 + cursor 分页，§82-119/217-235） ----
  /* 1.6.0 问题4 + 验收②：soft 刷新目标深度 = max(已加载数, 页大小)。
     旧版再 Math.min(cap, n) 截到服务端单页上限（gaps le=200 / events
     le=100）——用户 cursor 加载到 220 条后，轮询 soft 刷新只拉 200 条整体
     替换，深分页回缩（220→200 / 120→100）。验收②：cap 由 _histFetchChunks
     分块拉取承担，本函数不再截断（cap 参数保留兼容签名）。 */
  function _histSoftLimit(loaded, page, cap) {
    var n = loaded || 0;
    if (n < page) n = page;
    return n;
  }

  /* 1.6.0 验收②：分块拉取——按 cursor 以 cap 页（服务端单页 le 上限）拉
     取 want 条，全部拉完才 done({items, hasMore, cursor, ok})。中途
     isCurrent() 变假（更新代次已启动）→ 整体放弃、不调 done；任一页失败
     → ok=false（调用方保留旧列表，防闪烁）。apiGet 可注入（check_frontend
     单测），缺省用本模块 api.get。want 拉满但服务端仍有更多时 hasMore
     如实上报（「显示更多」按钮续链）。 */
  function _histFetchChunks(isCurrent, want, cap, initialCursor, urlFor, extract, done, apiGet) {
    var get = apiGet || api.get;
    var items = [];
    var cursor = initialCursor || null;
    var dead = false;
    var lastMore = false;
    function step() {
      if (dead) return;
      var lim = Math.min(cap, want - items.length);
      if (lim <= 0) { done({ items: items, hasMore: lastMore, cursor: cursor, ok: true }); return; }
      get(urlFor(lim, cursor)).then(function (d) {
        if (dead || !isCurrent()) { dead = true; return; }
        var arr = extract(d) || [];
        items = items.concat(arr);
        cursor = d.next_cursor || null;
        lastMore = !!d.has_more;
        if (!lastMore || arr.length === 0) {
          done({ items: items, hasMore: lastMore, cursor: cursor, ok: true });
          return;
        }
        step();
      }).catch(function () {
        if (dead) return;
        dead = true;
        done({ items: items, hasMore: lastMore, cursor: cursor, ok: false });
      });
    }
    step();
  }
  function refreshHistoryGaps(reset, append) {
    // reset=true 范围/筛选变化清空重拉；append=true 显示更多 cursor 追加；
    // 否则 soft 刷新（轮询）→ 分块重拉已加载范围（验收②：旧版单页上限截断
    // 致 220→200 回缩），拉完原子替换，不清屏（§303-304 避免闪烁；问题4）。
    var gen = ++state.histGapsGen;
    if (reset) { state.histGaps = []; state.histGapsCursor = null; state.histGapsHasMore = false; state.histGapExpanded = {}; state.histGapsShowAll = false; }
    if (!append) state.histGapsCursor = null;
    state.histGapsLoading = true;
    function isCurrent() { return gen === state.histGapsGen; }
    function urlFor(lim, cursor) {
      var params = historyRangeParams() + "&limit=" + lim;
      if (state.histGapSource) params += "&source=" + state.histGapSource;
      if (state.histGapRisk) params += "&risk=" + state.histGapRisk;
      // 趋势点击 → 筛选到该桶（§81-83）
      if (state.histGapBucket) {
        params += "&sub_start_ts=" + state.histGapBucket.start + "&sub_end_ts=" + state.histGapBucket.end;
      }
      if (cursor) params += "&cursor=" + encodeURIComponent(cursor);
      return "/api/history/gaps?" + params;
    }
    var extract = function (d) { return d.gaps; };
    function finish(r) {
      if (!isCurrent()) return; // 过期响应丢弃（§302 range/filter race）
      if (!r.ok) {
        state.histGapsLoading = false;
        console.warn("history gaps refresh failed（保留已加载列表）");
        return;
      }
      state.histGaps = append ? (state.histGaps || []).concat(r.items) : r.items;
      state.histGapsCursor = r.cursor;
      state.histGapsHasMore = !!r.hasMore;
      state.histGapsLoading = false;
      // 拉完下一页后展开全部已加载项：desktop 单页量 == 首屏量（§114-119）
      if (append) state.histGapsShowAll = true;
      renderGapsTable();
    }
    if (append) {
      // cursor 下一页：单页（want=cap=20），从当前 cursor 续拉
      _histFetchChunks(isCurrent, 20, 20, state.histGapsCursor, urlFor, extract, finish);
    } else {
      // reset=首页；soft=分块重拉已加载范围（验收②——深分页不再回缩单页上限）
      var want = _histSoftLimit(state.histGaps.length, 20, 200);
      _histFetchChunks(isCurrent, want, 200, null, urlFor, extract, finish);
    }
  }
  function renderGapsTable() {
    var tbody = $("gapsTbody");
    if (!tbody) return;
    var gaps = state.histGaps || [];
    var wrap = $("gapsTableWrap"), empty = $("gapsEmpty");
    var cnt = $("gapsCountLabel");
    // 趋势时段筛选：标签提示当前筛选到的桶（再次点击趋势取消）
    if (cnt && state.histGapBucket) {
      var bp = null;
      if (state.historyTrend && state.historyTrend.points) {
        state.historyTrend.points.forEach(function (p) { if (p.ts === state.histGapBucket.start) bp = p; });
      }
      var seg = bp && bp.label ? " · 时段 " + bp.label : "";
      cnt.textContent = (gaps.length ? gaps.length + " 个已加载" : "0 个") + seg + "（点击趋势图可取消）";
      cnt.classList.add("warn");
    } else if (cnt) {
      cnt.textContent = (gaps.length ? gaps.length + " 个已加载" : "0 个");
      cnt.classList.remove("warn");
    }
    ui.setEmptyState(empty, gaps.length === 0);
    if (!gaps.length) { tbody.innerHTML = ""; if (wrap) wrap.style.display = "none"; var row = $("gapsMoreRow"); if (row) row.hidden = true; return; }
    if (wrap) wrap.style.display = "";
    // 分页（§114-119/217-220）：desktop 初始 20，mobile 初始 8；"显示更多"先展示
    // 本地已加载的余量，再用 cursor 拉下一页。无固定高度内部滚动，仅页面外层滚动。
    var isMobile = window.matchMedia("(max-width: 987px)").matches;
    var PAGE = isMobile ? 8 : 20;
    var limit = state.histGapsShowAll ? gaps.length : Math.min(PAGE, gaps.length);
    var shown = gaps.slice(0, limit);
    tbody.innerHTML = shown.map(function (g) {
      var tc = gapTimeCell(g);
      var src = GAP_SOURCE_LABELS[g.source] || g.source || "--";
      var riskCls = g.token_risk === "lost" ? " cell-bad" : g.token_risk === "time_uncertain" ? " cell-warn" : "";
      var reasonTitle = g.reason_inferred ? escAttr(g.reason_inferred_note || "推定") : escAttr(g.reason);
      return "<tr class='gap-row' data-id='" + g.id + "' data-date='" + escAttr(tc.primary) + "'>" +
        "<td data-label='时间' class='cell-time' title='" + escAttr(tc.full) + "'>" + escText(tc.primary) + "</td>" +
        "<td data-label='持续时间'>" + F.formatDuration(g.duration_seconds == null ? 0 : g.duration_seconds) + "</td>" +
        "<td data-label='来源'>" + escText(src) + "</td>" +
        "<td data-label='原因' class='cell-wrap' title='" + escAttr(reasonTitle) + "'>" + escText(g.reason_label || GAP_REASON_LABELS[g.reason] || "原因未确定") + "</td>" +
        "<td data-label='Token 风险' class='" + riskCls + "'>" + escText(g.token_risk_label || "无") + "</td>" +
        "</tr>" +
        (state.histGapExpanded[g.id] ? gapDetailRow(g) : "");
    }).join("");
    // 显示更多（本地余量优先；本地空了且有更多 -> 拉下一页）
    var moreRow = $("gapsMoreRow"), moreBtn = $("gapsMoreBtn");
    if (moreRow && moreBtn) {
      if (limit < gaps.length || state.histGapsHasMore) {
        moreRow.hidden = false;
        var nextLabel = limit < gaps.length
          ? "显示更多（还有 " + (gaps.length - limit) + " 条）"
          : "显示更多（还有更多）";
        moreBtn.textContent = nextLabel;
        moreBtn.onclick = function () {
          if (limit < gaps.length) { state.histGapsShowAll = true; renderGapsTable(); }
          else refreshHistoryGaps(false, true); // append=true：cursor 拉下一页（§217-235）
        };
      } else moreRow.hidden = true;
    }
    bindGapRowExpand();
  }
  function gapDetailRow(g) {
    var lines = ["时间 " + F.formatDateTime(g.start) + (g.end ? " → " + F.formatDateTime(g.end) : "")];
    lines.push("持续 " + F.formatDuration(g.duration_seconds == null ? 0 : g.duration_seconds));
    lines.push("来源 " + (GAP_SOURCE_LABELS[g.source] || g.source || "--"));
    lines.push("原因 " + (g.reason_label || "原因未确定") + (g.reason_inferred ? "（推定）" : ""));
    if (g.reason_inferred_note) lines.push("推定依据 " + g.reason_inferred_note);
    lines.push("Token 风险 " + (g.token_risk_label || "无") + "（raw " + g.reason + " / loss=" + (g.possible_token_loss ? 1 : 0) + "）");
    return "<tr class='gap-detail-row' data-id='" + g.id + "'><td colspan='5' data-label='详情'>" +
      "<div class='gap-detail'>" + lines.map(escText).join("<br>") + "</div></td></tr>";
  }
  function bindGapRowExpand() {
    document.querySelectorAll("#gapsTbody .gap-row").forEach(function (tr) {
      if (tr.dataset.bound) return; tr.dataset.bound = "1";
      tr.style.cursor = "pointer";
      tr.addEventListener("click", function () {
        var id = tr.dataset.id;
        state.histGapExpanded[id] = !state.histGapExpanded[id];
        renderGapsTable();
      });
    });
  }
  function initHistoryGapsFilters() {
    var s = $("gapSourceFilter"); if (s && !s.dataset.bound) { s.dataset.bound = "1"; s.addEventListener("change", function () { state.histGapSource = s.value; applyHistoryRange(true); }); }
    var r = $("gapRiskFilter"); if (r && !r.dataset.bound) { r.dataset.bound = "1"; r.addEventListener("change", function () { state.histGapRisk = r.value; applyHistoryRange(true); }); }
  }

  // ---- 监控事件（Presentation Layer 后端已给 display_*；前端筛选/搜索/Timeline，§128-184） ----
  function refreshHistoryEvents(reset, append) {
    // reset=true：范围/筛选变化 -> 清空重拉；append=true：显示更多 -> cursor 拉下一页；
    // 否则 soft 刷新（轮询）→ 分块重拉已加载范围（验收②：旧版单页上限截断
    // 致 120→100 回缩），拉完原子替换，不清屏（避免闪烁 §303-304；问题4）。
    var gen = ++state.histEventsGen;
    if (reset) { state.histEvents = []; state.histEventsCursor = null; state.histEventsHasMore = false; state._evExpanded = {}; }
    if (!append) state.histEventsCursor = null;
    state.histEventsLoading = true;
    function isCurrent() { return gen === state.histEventsGen; }
    function urlFor(lim, cursor) {
      var params = historyRangeParams() + "&limit=" + lim;
      if (state.histEventCategory) params += "&category=" + encodeURIComponent(state.histEventCategory);
      if (state.histEventSeverity) params += "&min_severity=" + state.histEventSeverity;
      if (state.histEventSearch) params += "&search=" + encodeURIComponent(state.histEventSearch);
      // v1.7 Iris：来源（提供商）/服务器/模型筛选（后端 /api/events 同名参数）
      if (state.histEventSource) params += "&source=" + state.histEventSource;
      if (state.histEventServer) params += "&server=" + encodeURIComponent(state.histEventServer);
      if (state.histEventModel) params += "&model=" + encodeURIComponent(state.histEventModel);
      if (cursor) params += "&cursor=" + encodeURIComponent(cursor);
      return "/api/events?" + params;
    }
    var d0 = null;
    var extract = function (d) { if (!d0) d0 = d; return d.events; };
    function finish(r) {
      if (!isCurrent()) return;
      if (!r.ok) {
        state.histEventsLoading = false;
        console.warn("history events refresh failed（保留已加载列表）");
        return;
      }
      state.histEvents = append ? (state.histEvents || []).concat(r.items) : r.items;
      state.histEventsCursor = r.cursor;
      state.histEventsHasMore = !!r.hasMore;
      state.histEventsLoading = false;
      // 分类 Filter 选项（后端给固定分类）
      if (d0 && d0.categories && !$("evCategoryFilter").dataset.seeded) {
        var sel = $("evCategoryFilter");
        d0.categories.forEach(function (c) { var o = document.createElement("option"); o.value = c; o.textContent = c; sel.appendChild(o); });
        sel.dataset.seeded = "1";
      }
      renderEventsList();
    }
    if (append) {
      // cursor 下一页：单页（want=cap=30），从当前 cursor 续拉
      _histFetchChunks(isCurrent, 30, 30, state.histEventsCursor, urlFor, extract, finish);
    } else {
      // reset=首页；soft=分块重拉已加载范围（验收②——深分页不再回缩）
      var want = _histSoftLimit(state.histEvents.length, 30, 100);
      _histFetchChunks(isCurrent, want, 100, null, urlFor, extract, finish);
    }
  }
  function evSeverityIcon(sev) {
    var map = { info: "info", success: "success", warning: "warning", error: "error" };
    var cls = sev === "error" ? " ev-sev-error" : sev === "warning" ? " ev-sev-warn" : sev === "success" ? " ev-sev-ok" : " ev-sev-info";
    var icon = LM.icons && LM.icons.get(map[sev] || "info");
    return "<span class='ev-sev" + cls + "' title='" + escAttr(sev) + "'>" + (icon || "") + "</span>";
  }
  function renderEventsList() {
    var events = state.histEvents || [];
    var empty = $("eventsEmpty"), wrapEl = $("eventsTableWrap"), tl = $("evTimeline");
    var cnt = $("eventsCountLabel");
    if (cnt) cnt.textContent = events.length + " 条已加载";
    ui.setEmptyState(empty, events.length === 0);
    var isMobile = window.matchMedia("(max-width: 987px)").matches;
    if (isMobile) {
      if (wrapEl) wrapEl.style.display = "none";
      if (tl) { tl.hidden = false; renderEvTimeline(); }
    } else {
      if (tl) tl.hidden = true;
      renderEventsTable();
    }
    // 显示更多
    var moreRow = $("evMoreRow"), moreBtn = $("evMoreBtn");
    if (moreRow && moreBtn) {
      if (state.histEventsHasMore) { moreRow.hidden = false; moreBtn.textContent = "显示更多（还有更多）"; moreBtn.onclick = function () { refreshHistoryEvents(false, true); }; }
      else { moreRow.hidden = true; }
    }
  }
  function renderEventsTable() {
    var tbody = $("eventsTbody"), wrapEl = $("eventsTableWrap");
    if (!tbody) return;
    var events = state.histEvents || [];
    if (!events.length) { tbody.innerHTML = ""; if (wrapEl) wrapEl.style.display = "none"; return; }
    if (wrapEl) wrapEl.style.display = "";
    tbody.innerHTML = events.map(function (ev) {
      var full = F.formatDateTime(ev.timestamp);
      var time = F.formatClock(ev.timestamp);
      var detail = ui.humanizeEventDetails(ev) || "";
      var rawDetail = ""; try { rawDetail = ev.details && typeof ev.details === "object" ? JSON.stringify(ev.details) : (ev.details || ""); } catch (e) { rawDetail = String(ev.details || ""); }
      var src = ev.display_source || ev.source || "—";
      return "<tr class='ev-row' data-id='" + ev.id + "' data-date='" + (ev.timestamp ? String(ev.timestamp) : "") + "'>" +
        "<td data-label='时间' title='" + escAttr(full) + "'>" + escText(time) + "</td>" +
        "<td data-label='事件' class='ev-title'>" + evSeverityIcon(ev.display_severity) + escText(ev.display_title) + "</td>" +
        "<td data-label='来源'>" + escText(src) + "</td>" +
        "<td data-label='详情' class='ev-detail' title='" + escAttr(rawDetail || detail) + "'>" + escText(detail || ev.display_category) + "</td>" +
        "</tr>" +
        (state._evExpanded && state._evExpanded[ev.id] ? evDetailRow(ev, rawDetail) : "");
    }).join("");
    document.querySelectorAll("#eventsTbody .ev-row").forEach(function (tr) {
      if (tr.dataset.bound) return; tr.dataset.bound = "1";
      tr.style.cursor = "pointer";
      tr.addEventListener("click", function () {
        var id = tr.dataset.id;
        state._evExpanded = state._evExpanded || {};
        state._evExpanded[id] = !state._evExpanded[id];
        renderEventsTable();
      });
    });
  }
  // v1.7 Iris 事件详情：端点/模型/变化（旧→新）/Schema/请求 id + 原始 JSON（折叠）。
  // 字段来自 details_json（与 /api/events/facets 同口径：url/model/model_alias）
  function evDetailRow(ev, rawDetail) {
    var d = ev.details && typeof ev.details === "object" ? ev.details : null;
    var rows = [];
    function addRow(k, vHtml) { rows.push("<div class='evd-row'><span class='evd-k'>" + escText(k) + "</span><span class='evd-v'>" + vHtml + "</span></div>"); }
    addRow("时间", escText(F.formatDateTime(ev.timestamp)));
    addRow("事件", escText(ev.display_title || "—") + (ev.event_type ? " <span class='evd-raw-key'>" + escText(ev.event_type) + "</span>" : ""));
    addRow("分类", escText((ev.display_category || "—") + " · " + (ev.display_severity || "—")));
    addRow("来源", escText(ev.display_source || ev.source || "—") + (ev.source ? " <span class='evd-raw-key'>" + escText(ev.source) + "</span>" : ""));
    if (d) {
      if (d.url) addRow("端点", "<span class='evd-url'>" + escText(d.url) + "</span>");
      if (d.model || d.model_alias) addRow("模型", escText(d.model || d.model_alias) + (d.model && d.model_alias && d.model !== d.model_alias ? "（" + escText(d.model_alias) + "）" : ""));
      if (d.previous != null && d.current != null) addRow("变化", "<span class='evd-url'>" + escText(String(d.previous)) + " → " + escText(String(d.current)) + "</span>");
      if (d.from != null && d.to != null) addRow("Schema", escText(String(d.from) + " → " + String(d.to)));
      if (d.request_id != null || d.seq != null) addRow("请求", escText([d.request_id != null ? "id " + d.request_id : "", d.seq != null ? "seq " + d.seq : "", d.outcome || ""].filter(Boolean).join(" · ")));
    }
    var summary = ui.humanizeEventDetails(ev) || "";
    if (summary) addRow("摘要", escText(summary));
    var json = rawDetail ? "<details class='evd-json'><summary>原始详情 JSON</summary><code>" + escText(rawDetail) + "</code></details>" : "";
    return "<tr class='ev-detail-row' data-id='" + ev.id + "'><td colspan='4' data-label='详情'>" +
      "<div class='ev-detailbox'>" + rows.join("") + json + "</div></td></tr>";
  }
  function renderEvTimeline() {
    var tl = $("evTimeline"); if (!tl) return;
    var events = state.histEvents || [];
    tl.innerHTML = events.map(function (ev) {
      var full = F.formatDateTime(ev.timestamp);
      var detail = ui.humanizeEventDetails(ev) || ev.display_category;
      return "<li class='ev-tl-item' data-date='" + (ev.timestamp ? String(ev.timestamp) : "") + "' title='" + escAttr(full) + "'>" +
        "<div class='ev-tl-time'>" + escText(F.formatClock(ev.timestamp)) + "</div>" +
        "<div class='ev-tl-line'><span class='ev-tl-dot'></span>" +
        "<div class='ev-tl-body'><div class='ev-tl-title'>" + escText(ev.display_title) + "</div>" +
        "<div class='ev-tl-detail'>" + escText(detail) + "</div></div></div></div>";
    }).join("");
  }
  function initHistoryEventFilters() {
    var c = $("evCategoryFilter"); if (c && !c.dataset.bound) { c.dataset.bound = "1"; c.addEventListener("change", function () { state.histEventCategory = c.value; applyHistoryRange(true); }); }
    var s = $("evSeverityFilter"); if (s && !s.dataset.bound) { s.dataset.bound = "1"; s.addEventListener("change", function () { state.histEventSeverity = s.value; applyHistoryRange(true); }); }
    var q = $("evSearch"); if (q && !q.dataset.bound) { q.dataset.bound = "1"; var t; q.addEventListener("input", function () { clearTimeout(t); t = setTimeout(function () { state.histEventSearch = q.value.trim(); applyHistoryRange(true); }, 300); }); }
    // v1.7 Iris：来源（提供商）/服务器/模型 facets（服务器/模型选项来自 /api/events/facets，
    // 仅匹配详情中记录了该字段的事件；Range 变化时 loadEventFacets 刷新）
    var src = $("evSourceFilter"); if (src && !src.dataset.bound) { src.dataset.bound = "1"; src.addEventListener("change", function () { state.histEventSource = src.value; applyHistoryRange(true); }); }
    var sv = $("evServerFilter"); if (sv && !sv.dataset.bound) { sv.dataset.bound = "1"; sv.addEventListener("change", function () { state.histEventServer = sv.value; applyHistoryRange(true); }); }
    var md = $("evModelFilter"); if (md && !md.dataset.bound) { md.dataset.bound = "1"; md.addEventListener("change", function () { state.histEventModel = md.value; applyHistoryRange(true); }); }
  }
  // v1.7 Iris：刷新服务器/模型 facets 选项（与事件列表同 Range 口径；force 或 Range 变化才发请求）
  function loadEventFacets(force) {
    var params = historyRangeParams();
    if (!force && state.histFacetsRange === params) return;
    state.histFacetsRange = params;
    function fill(selId, stateKey, allLabel, list) {
      var sel = $(selId); if (!sel) return false;
      list = list || [];
      var cur = state[stateKey];
      sel.innerHTML = "<option value=''>" + escText(allLabel) + "</option>" +
        list.map(function (v) { return "<option value='" + escAttr(v) + "'>" + escText(v) + "</option>"; }).join("");
      if (cur && list.indexOf(cur) >= 0) { sel.value = cur; return false; } // 保留当前选择
      var changed = !!cur; // 有当前值但已不在列表 -> 重置（需重拉）；本就无选择则不算变化
      state[stateKey] = ""; sel.value = ""; return changed;
    }
    api.get("/api/events/facets?" + params).then(function (d) {
      var r1 = fill("evServerFilter", "histEventServer", "全部服务器", d && d.servers);
      var r2 = fill("evModelFilter", "histEventModel", "全部模型", d && d.models);
      if (r1 || r2) refreshHistoryEvents(true); // 选择失效 -> 按重置口径重拉
    }).catch(function () { /* 失败保留现有选项（graceful：筛选仍可用） */ });
  }
  // v1.7 Iris：清空事件（需确认；删除全部记录，不受当前 Range/筛选影响）
  function initHistoryClearEvents() {
    var btn = $("btnClearEvents"); if (!btn || btn.dataset.bound) return;
    btn.dataset.bound = "1";
    btn.addEventListener("click", function () {
      ui.modal({
        title: "清空事件列表",
        text: "将永久删除全部监控事件记录（不受当前时间范围与筛选影响）。\n\n保留：采集缺口、实时采样、每日统计与计数器基线。\n\n此操作不可撤销。",
        okLabel: "清空",
        danger: true,
        onDone: function (ok) { if (ok) doClearEvents(btn); },
      });
    });
  }
  function doClearEvents(btn) {
    btn.disabled = true; var old = btn.textContent; btn.textContent = "清空中…";
    api.post("/api/events/clear", { confirm: true }).then(function (data) {
      if (data && data.success) {
        ui.toast("事件列表已清空（" + (data.deleted || 0) + " 条）。", "ok");
        loadEventFacets(true);
        applyHistoryRange(true);
      } else {
        ui.toast("清空失败：" + ((data && data.error && data.error.message) || "未知错误"), "err");
      }
    }).catch(function (e) {
      var msg = e && e.body && e.body.error && e.body.error.message ? e.body.error.message : (e && e.message ? e.message : e);
      ui.toast("清空失败：" + msg, "err");
    }).finally(function () { btn.disabled = false; btn.textContent = old; });
  }

  // ---- Range 控件（segmented + 自定义日历，§18-24） ----
  function initHistoryRange() {
    var el = $("historyRange");
    var rangeSeg = null;
    if (el && !el.dataset.wired) {
      el.dataset.wired = "1";
      rangeSeg = ui.segmented(el, [
        { value: "24h", label: "24 小时" },
        { value: "7d", label: "7 天" },
        { value: "30d", label: "30 天" },
        { value: "all", label: "全部" },
      ], state.historyRange, function (v) {
        state.historyRange = v; state.historyCustom = null; state.histGapBucket = null;
        applyHistoryRange(true);
      });
    }
    // 自定义范围弹层（复用 usage 的 range-popover 模式，独立 id）
    var btn = $("historyRangeCustom");
    if (btn && !btn.dataset.wired) {
      btn.dataset.wired = "1";
      var iconEl = $("historyRangeCustomIcon"); if (iconEl && LM.icons) iconEl.innerHTML = LM.icons.get("calendar");
      var pop = $("historyRangePopover"), startIn = $("historyRangeStart"), endIn = $("historyRangeEnd"), hint = $("historyRangeHint");
      if (pop) {
        function todayStr() { var d = new Date(); return d.getFullYear() + "-" + F.pad2(d.getMonth() + 1) + "-" + F.pad2(d.getDate()); }
        function close() { pop.hidden = true; btn.setAttribute("aria-expanded", "false"); }
        function open() {
          var today = todayStr();
          if (startIn) { startIn.max = today; if (!startIn.value) startIn.value = _addDays(today, -6); }
          if (endIn) { endIn.max = today; if (!endIn.value) endIn.value = today; }
          pop.hidden = false; var r = btn.getBoundingClientRect();
          var pw = pop.offsetWidth, ph = pop.offsetHeight;
          var left = Math.min(r.right - pw, window.innerWidth - pw - 8); if (left < 8) left = 8;
          var top = r.bottom + 6; if (top + ph > window.innerHeight - 8) top = Math.max(8, r.top - ph - 6);
          pop.style.left = left + "px"; pop.style.top = top + "px"; btn.setAttribute("aria-expanded", "true");
          if (endIn) endIn.focus();
        }
        function apply() {
          var s = startIn ? startIn.value : "", e = endIn ? endIn.value : "";
          if (!/^\d{4}-\d{2}-\d{2}$/.test(s) || !/^\d{4}-\d{2}-\d{2}$/.test(e)) { if (hint) { hint.textContent = "请选择开始与结束日期。"; hint.classList.add("bad"); } return; }
          if (s > e) { if (hint) { hint.textContent = "开始日期不能晚于结束日期。"; hint.classList.add("bad"); } return; }
          state.historyCustom = { start_date: s, end_date: e }; state.historyRange = "custom"; state.histGapBucket = null;
          // 1.6.0 问题4：custom 无对应预设项——清除「7 天」等高亮残留
          // （segmented .set 无匹配 → 全部 aria-pressed=false）
          if (rangeSeg) rangeSeg.set("custom");
          close(); applyHistoryRange(true);
        }
        btn.addEventListener("click", function (ev) { ev.stopPropagation(); if (!pop.hidden) close(); else open(); });
        var cancel = $("historyRangeCancel"); if (cancel) cancel.addEventListener("click", close);
        var applyBtn = $("historyRangeApply"); if (applyBtn) applyBtn.addEventListener("click", apply);
        if (endIn) endIn.addEventListener("keydown", function (ev) { if (ev.key === "Enter") apply(); });
        document.addEventListener("click", function (ev) { if (!pop.hidden && !pop.contains(ev.target) && !btn.contains(ev.target)) close(); });
      }
    }
    initHistoryGapsFilters();
    initHistoryEventFilters();
    initHistoryClearEvents(); // v1.7 Iris：清空事件（需确认）
  }
  // Range 变化：一次拉 summary + trend + gaps + events（§19-24 控制四个 Section；DB 状态/最后采样不重拉）
  function applyHistoryRange(hard) {
    // hard=true（进页 / 切 Range / 切 Filter）：缺口+事件清空重拉。
    // hard=false（轮询，§303-304）：soft 刷新——不清屏，缺口/事件保留已加载范围原子替换（问题4）。
    updateHistoryRangeSummary(); // 1.6 步骤三：顶部范围摘要即时反馈（不等数据返回）
    // 1.6 阶段五：实时/历史频率分离——gaps/events 保持 2s 实时节奏；summary/trend/health
    // 为聚合口径，节流至 10s 一次（hard 刷新与首次进页豁免；基线：历史页 41 req/10s → ~28）。
    // 1.6.0 问题4：historyGen 仅在聚合发射时递增——旧版每次调用无条件 ++gen，
    // 2s 轮询心跳会让 10s 聚合响应到达时 gen 已变 → 被静默丢弃（summary/trend
    // 停留旧值）。soft 心跳不再触碰 gen。
    var nowMs = Date.now();
    if (hard || state.histAggAt <= nowMs) {
      var gen = ++state.historyGen;
      state.histAggAt = nowMs + 10000;
      Promise.allSettled([
        api.get("/api/history/summary?" + historyRangeParams()),
        api.get("/api/history/trend?" + historyRangeParams()),
        api.get("/api/health"),
      ]).then(function (rs) {
        if (gen !== state.historyGen) return;
        if (rs[0].status === "fulfilled") state.historySummary = rs[0].value;
        if (rs[1].status === "fulfilled") state.historyTrend = rs[1].value;
        if (rs[2].status === "fulfilled") state.health = rs[2].value; // DB 状态（Range 无关，§240-262）
        renderHistorySummary();
        renderHistoryTrend();
      });
    }
    refreshHistoryGaps(!!hard);
    refreshHistoryEvents(!!hard);
    loadEventFacets(false); // v1.7 Iris：Range 变化时刷新服务器/模型 facets（Range 未变则 no-op）
  }
  function refreshHistoryNow(hard) { applyHistoryRange(hard !== false); } // 默认硬刷新（进页/手动）；轮询传 false
  // 导出（遵守当前 Range；UTF-8 BOM，§197-213）
  function exportHistoryCsv(kind) {
    var params = historyRangeParams();
    if (kind === "gaps") {
      if (state.histGapSource) params += "&source=" + state.histGapSource;
      if (state.histGapRisk) params += "&risk=" + state.histGapRisk;
    }
    if (kind === "events") {
      if (state.histEventCategory) params += "&category=" + encodeURIComponent(state.histEventCategory);
      if (state.histEventSearch) params += "&search=" + encodeURIComponent(state.histEventSearch);
      // v1.7 Iris：导出与列表同口径——补级别/来源/服务器/模型筛选
      if (state.histEventSeverity) params += "&min_severity=" + state.histEventSeverity;
      if (state.histEventSource) params += "&source=" + state.histEventSource;
      if (state.histEventServer) params += "&server=" + encodeURIComponent(state.histEventServer);
      if (state.histEventModel) params += "&model=" + encodeURIComponent(state.histEventModel);
    }
    var url = { token: "/api/data/export/daily.csv", gpu: "/api/data/export/gpu_daily.csv",
                gaps: "/api/data/export/gaps.csv", events: "/api/data/export/events.csv" }[kind];
    // token/gpu daily 与 gaps/events 同遵守范围（1.5.0 B5 起 preset 也支持，
    // 后端 _export_date_range 与 /api/daily 同源口径）
    window.location.href = url + "?" + params;
  }
  function bindHistoryExports() {
    var map = [ ["btnExportCsv", "token"], ["btnExportGpuCsv", "gpu"], ["btnExportGapsCsv", "gaps"], ["btnExportEventsCsv", "events"] ];
    map.forEach(function (pair) {
      var el = $(pair[0]);
      if (el && !el.dataset.bound) { el.dataset.bound = "1"; el.addEventListener("click", function () { exportHistoryCsv(pair[1]); }); }
    });
  }

  /* ================= GPU 页（；UI-002 签名重建） ================= */
  /* Round-4 GPU 页：性能限制原因 -> 展示名/级别（§43-51）。
     GPU Idle 是**运行状态**（空闲），不是性能限制，单独拆出；
     真实限制按 功耗 amber / 温度 amber-red / 硬件降速 warning 着色。 */
  var GPU_THROTTLE_MAP = [
    ["GPU Idle", "空闲", "idle"],
    ["SW Power Cap", "功耗限制", "power"],
    ["SW Power Capping Throttle", "功耗限制", "power"],
    ["HW Power Brake Slowdown", "功耗限制（硬件）", "power"],
    ["SW Thermal Slowdown", "温度限制", "thermal"],
    ["SW Thermal Capping Throttle", "温度限制", "thermal"],
    ["HW Thermal Slowdown", "温度限制（硬件）", "thermal"],
    ["HW Slowdown", "硬件降速", "hw"],
    ["Applications Clocks Setting", "应用时钟限制", "app"],
    ["Sync Boost", "Sync Boost", "other"],
  ];
  function gpuThrottleInfo(reasons) {
    var level = "none";
    var order = { none: 0, other: 1, app: 2, power: 3, thermal: 4, hw: 5 };
    var labels = [];
    (reasons || []).forEach(function (r) {
      var hit = null;
      for (var i = 0; i < GPU_THROTTLE_MAP.length; i++) if (GPU_THROTTLE_MAP[i][0] === r) { hit = GPU_THROTTLE_MAP[i]; break; }
      labels.push(hit ? hit[1] : r);
      var lv = hit ? hit[2] : "other";
      if (lv !== "idle" && order[lv] > order[level]) level = lv;
    });
    return { labels: labels, level: level, hasIdle: (reasons || []).indexOf("GPU Idle") > -1 };
  }

  /* 型号短名（selector chip / 能耗行）：去厂商前缀；UUID 稳定，index 重排不串卡 */
  function gpuShortName(name) {
    if (!name) return "";
    var s = String(name).replace(/^NVIDIA\s+/i, "").replace(/^[A-Z]+\s+Tesla\s+/i, "");
    return s || name;
  }

  /* 高级区"有值才渲染"的一行（key/value/可选 tooltip/可选 dim） */
  function _gpuAdvRow(k, v, tip, dim) {
    var row = document.createElement("div");
    row.className = "adv-row";
    var key = document.createElement("span");
    key.className = "k";
    key.textContent = k;
    if (tip) key.title = tip;
    var val = document.createElement("span");
    val.className = "v" + (dim ? " dim" : "");
    val.textContent = v;
    row.appendChild(key);
    row.appendChild(val);
    return row;
  }

  function _buildGpuCard(g) {
    var card = document.createElement("div");
    card.className = "gpu-device";
    card.dataset.uuid = g.uuid || "";
    var head = document.createElement("div");
    head.className = "gpu-device-head";
    var idx = document.createElement("span");
    idx.className = "gpu-idx";
    idx.textContent = "GPU " + (g.index == null ? "?" : g.index);
    var name = document.createElement("span");
    name.className = "gpu-name";
    name.textContent = g.name || "";
    name.title = g.name || "";
    head.appendChild(idx);
    head.appendChild(name);
    card.appendChild(head);

    // ---- 第一层：核心指标 2×2（GPU 利用率 / 显存占用 / 温度 / 功耗）----
    // 数值一律 primary text 色，不随阈值变色（§193-200）；N/A 用 -- 弱化。
    var vram = (g.memory_used_mb == null || g.memory_total_mb == null) ? F.NA :
      (g.memory_used_mb / 1024).toFixed(1) + " / " + (g.memory_total_mb / 1024).toFixed(1) + " GiB";
    var core = [
      ["GPU 利用率", g.utilization_percent == null ? F.NA : F.formatPercent(g.utilization_percent, 0)],
      ["显存占用", vram],
      ["温度", F.formatTemp(g.temperature_c)],
      ["功耗", F.formatPower(g.power_draw_w)],
    ];
    var coreGrid = document.createElement("div");
    coreGrid.className = "gd-core";
    core.forEach(function (r) {
      var cell = document.createElement("div");
      cell.className = "gd-cell";
      var k = document.createElement("div");
      k.className = "gd-k";
      k.textContent = r[0];
      var v = document.createElement("div");
      v.className = "gd-v" + (r[1] === F.NA ? " dim" : "");
      v.textContent = r[1];
      cell.appendChild(k);
      cell.appendChild(v);
      coreGrid.appendChild(cell);
      // VRAM 进度条跟随"显存占用"单元（视觉归属同一指标）
      if (r[0] === "显存占用" && g.memory_usage_percent != null) {
        var bar = document.createElement("div");
        bar.className = "vram-bar";
        var fill = document.createElement("div");
        fill.className = "fill";
        fill.style.width = Math.max(0, Math.min(100, g.memory_usage_percent)) + "%";
        bar.appendChild(fill);
        cell.appendChild(bar);
      }
    });
    card.appendChild(coreGrid);

    // ---- 第二层：紧凑元信息（风扇/P-State/SM 时钟/显存时钟/PCIe）----
    // 1.6.0 二节「三卡同排指标对齐」：固定槽位——原条件 push（无值整行隐藏）
    // 使能力不同的卡同排时行错位（V100 无风扇行 vs T400 有）。现固定 5 行，
    // 缺失值显 dim "--"（不显 0，与 coreGrid 行为一致）。
    var pcieCur = (g.pcie_generation == null || g.pcie_width == null) ? null : "Gen" + g.pcie_generation + " x" + g.pcie_width;
    // 1.3.7 P3：fan_percent 是占空比（%）不是 RPM——标签与单位对齐
    var metaRows = [
      ["风扇占空比", g.fan_percent != null ? F.formatPercent(g.fan_percent, 0) : null],
      ["P-State", g.performance_state != null ? g.performance_state : null],
      ["SM 时钟", g.sm_clock_mhz != null ? Math.round(g.sm_clock_mhz) + " MHz" : null],
      ["显存时钟", g.memory_clock_mhz != null ? Math.round(g.memory_clock_mhz) + " MHz" : null],
      ["PCIe 链路", pcieCur],
    ];
    var meta = document.createElement("div");
    meta.className = "gd-meta";
    metaRows.forEach(function (r) {
      meta.appendChild(_gpuAdvRow(r[0], r[1] == null ? F.NA : r[1], "", r[1] == null));
    });
    card.appendChild(meta);

    // ---- 第三层：高级信息（details；桌面/手机都默认折叠，§32-34）----
    var adv = document.createElement("details");
    adv.className = "gpu-adv";
    adv.dataset.uuid = g.uuid || "";   // 展开态记录/自动折叠按 uuid 跟踪（UUID 稳定不串卡）
    advSummaryEl(adv);
    var advHas = false;
    function advAdd(node) { adv.appendChild(node); advHas = true; }

    if (g.memory_controller_percent != null) {
      advAdd(_gpuAdvRow("显存控制器利用率", F.formatPercent(g.memory_controller_percent, 0),
        "显存控制器的繁忙程度，与「显存占用」（已用/总量）是不同指标。"));
    }
    if (g.power_limit_w != null) {
      var pct = g.power_percent != null ? " · 占上限 " + F.formatPercent(g.power_percent, 0) : "";
      advAdd(_gpuAdvRow("功耗上限", F.formatPower(g.power_limit_w) + (g.power_draw_w != null ? " · 当前 " + F.formatPower(g.power_draw_w) : "") + pct));
    } else if (g.power_percent != null) {
      advAdd(_gpuAdvRow("功耗占上限", F.formatPercent(g.power_percent, 0)));
    }
    if (g.pcie_gen_max != null && g.pcie_width_max != null) {
      advAdd(_gpuAdvRow("PCIe 最大能力", "Gen" + g.pcie_gen_max + " x" + g.pcie_width_max));
    }
    if (g.pci_bus_id) advAdd(_gpuAdvRow("PCI Bus ID", g.pci_bus_id));
    if (g.uuid) advAdd(_gpuAdvRow("UUID", g.uuid, "GPU 唯一标识（nvidia-smi）；曲线颜色与过滤按此保持稳定。"));
    if (g.compute_mode) advAdd(_gpuAdvRow("Compute Mode", g.compute_mode));
    if (g.persistence_mode) advAdd(_gpuAdvRow("Persistence Mode", g.persistence_mode));

    // 运行状态 vs 性能限制（§43-51）：运行状态是**两值字段**（空闲 / 负载中），
    // 恒显示——GPU Idle 只是"空闲"这一值，不作 Warning（中性）；性能限制只在存在
    // 真实 throttle 原因（非纯 idle）时才显示，按级别着色。
    var thInfo = gpuThrottleInfo(g.throttle_reasons);
    if (thInfo.hasIdle) {
      advAdd(_gpuAdvRow("运行状态", "空闲（GPU Idle）", "GPU 当前无负载；这是运行状态，不是故障或性能限制。"));
    } else {
      advAdd(_gpuAdvRow("运行状态", "负载中", "GPU 当前有负载。"));
    }
    var realReasons = thInfo.labels.filter(function (l) { return l !== "空闲"; });
    if (realReasons.length && thInfo.level !== "none") {
      var lRow = _gpuAdvRow("性能限制", realReasons.join("、"),
        "nvidia-smi clocks_event_reasons：当前生效的性能限制原因（非故障告警）。");
      lRow.classList.add("throttle-row", "level-" + thInfo.level);
      advAdd(lRow);
    }

    // ---- ECC 健康（ecc == null -> 整个区块隐藏；unsupported 组不占位，§53-65）----
    if (g.ecc) {
      var ecc = g.ecc;
      var eccBlock = document.createElement("div");
      eccBlock.className = "gpu-ecc";
      var eccHead = document.createElement("div");
      eccHead.className = "gpu-ecc-head";
      eccHead.textContent = "ECC 模式 " + (ecc.enabled ? "已启用" : "已禁用");
      eccBlock.appendChild(eccHead);
      var eccKv = document.createElement("div");
      eccKv.className = "gpu-kv";
      function eccRow(label, val, tip) {
        var row = _gpuAdvRow(label, val == null ? F.NA : F.formatInt(val), tip, val == null);
        eccKv.appendChild(row);
      }
      eccRow("可纠正 · 易失性计数", ecc.corrected_volatile,
        "可纠正 ECC 错误（Volatile）：自上次重置（开机/驱动重启）以来的计数。");
      eccRow("可纠正 · 累计计数", ecc.corrected_aggregate,
        "可纠正 ECC 错误（Aggregate）：该 GPU 生命周期的累计计数。");
      eccRow("不可纠正 · 易失性计数", ecc.uncorrected_volatile,
        "不可纠正 ECC 错误（Volatile）：自上次重置以来；通常意味着显存数据损坏。");
      eccRow("不可纠正 · 累计计数", ecc.uncorrected_aggregate,
        "不可纠正 ECC 错误（Aggregate）：该 GPU 生命周期的累计计数。");
      if (ecc.retired_pages_single_bit != null || ecc.retired_pages_double_bit != null) {
        eccRow("退役页 · 单比特", ecc.retired_pages_single_bit,
          "因单比特 ECC 错误退役的显存页（硬件已隔离）。");
        eccRow("退役页 · 双比特", ecc.retired_pages_double_bit,
          "因双比特 ECC 错误退役的显存页（硬件已隔离）。");
        if (ecc.retired_pages_pending != null) {
          eccRow("退役页 · 待处理", ecc.retired_pages_pending ? "是" : "否",
            "Pending Page Blacklist：已标记、待重启后正式退役的页。");
        }
      }
      if (ecc.remapped_rows != null) {
        eccRow("重映射行", ecc.remapped_rows,
          "Remapped Rows：显存行重映射计数（部分架构支持）。");
      }
      eccBlock.appendChild(eccKv);
      advAdd(eccBlock);
    }

    // 无高级数据不渲染空壳 details
    if (advHas) {
      adv.open = !!(state.gpuAdvOpen && state.gpuAdvOpen[g.uuid]); // 重建时保留用户展开态
      card.appendChild(adv);
    }
    return card;
  }

  /* 高级区 summary（chevron 由 CSS ::before 提供；桌面手机都可见，§32-34 默认折叠） */
  function advSummaryEl(adv) {
    var advSummary = document.createElement("summary");
    advSummary.textContent = "高级信息";
    adv.appendChild(advSummary);
    adv.addEventListener("toggle", function () {
      if (adv.dataset.uuid) state.gpuAdvOpen[adv.dataset.uuid] = adv.open;
    });
  }

  /* ---- 1.7 Iris 单设备聚焦：选中解析 / 可见收敛 / 备注刷新 ----
   * 选中优先级：上次选中（仍在场）> 首个监控卡 > 首卡。
   * gpuVisible 收敛为 {选中设备:true, 其余:false} —— charts.js 与 renderGpuProcesses
   * 据此过滤，趋势图因此始终画单设备曲线。 */
  function _gpuResolveSelectedUuid(gpus, monitored) {
    var uids = (gpus || []).map(function (g) { return g.uuid; });
    if (state.gpuSelectedUuid != null && uids.indexOf(state.gpuSelectedUuid) >= 0) {
      return state.gpuSelectedUuid;
    }
    var m = monitored || [];
    for (var i = 0; i < m.length; i++) {
      if (uids.indexOf(m[i]) >= 0) return m[i];
    }
    return uids[0] || null;
  }

  function _gpuApplySingleVisible(gpus) {
    var sel = state.gpuSelectedUuid;
    (gpus || []).forEach(function (g) {
      state.gpuVisible[g.uuid] = (g.uuid === sel);
    });
  }

  function _gpuSelectedGpu() {
    var d = state.gpuStatus;
    var gpus = (d && d.available) ? (d.gpus || []) : [];
    var sel = null;
    gpus.forEach(function (g) { if (g.uuid === state.gpuSelectedUuid) sel = g; });
    return sel || gpus[0] || null;
  }

  /* 1.7 Iris：卡片构建 + 新鲜度徽标（applyGpuStatus 与选择器切换重渲染共用） */
  function _buildGpuCardFresh(g, d) {
    var card = _buildGpuCard(g);
    // §13-14 + 1.5.0 C8：五态判定收敛 LM.fresh（统一 3x/10x 阈值）——
    // fresh 不显示徽标；delayed/stale 保 last-known 值 + 标注状态与年龄。
    var st = fresh.state(d.stale_seconds != null ? d.stale_seconds * 1000 : null,
                         d.poll_interval_seconds);
    if (st === "delayed" || st === "stale") {
      var badge = document.createElement("span");
      badge.className = "gpu-stale";
      badge.textContent = st === "delayed" ? "数据延迟" : "数据已过期";
      badge.title = "最近一次成功采样在 " + Math.round(d.stale_seconds) + " 秒前（" + fresh.label(st) + "）。显示值为最后已知值。";
      card.appendChild(badge);
      card.classList.add("is-stale");
    } else if (g.sample_timestamp != null && d.poll_interval_seconds) {
      // 1.6 阶段一·修复8：页级新鲜但单卡陈旧（如 DB-only 历史卡、单卡采集
      // 中断）——按 3×poll_interval 阈值单独标注，避免"整页正常"掩盖个别卡
      // 的过期数据（客户端时钟近似；localhost 场景偏差可忽略）
      var ageSec = Date.now() / 1000 - g.sample_timestamp;
      if (ageSec > 3 * d.poll_interval_seconds) {
        var cb = document.createElement("span");
        cb.className = "gpu-stale";
        cb.textContent = "数据已过期";
        cb.title = "该卡最近一次成功采样在 " + Math.round(ageSec) + " 秒前。显示值为最后已知值。";
        card.appendChild(cb);
        card.classList.add("is-stale");
      }
    }
    return card;
  }

  /* 1.7 Iris：「当前设备」备注（趋势图标题右侧） */
  function _updateGpuSelNotes() {
    var noteEl = $("gpuSelChartNote");
    if (!noteEl) return;
    var g = _gpuSelectedGpu();
    if (g) {
      var nm = g.name || (g.index != null ? ("GPU " + g.index) : "");
      noteEl.textContent = nm ? ("当前设备：" + nm) : "";
    } else {
      noteEl.textContent = "";
    }
  }

  /* 1.7 Iris：设备选择器切换时仅重渲染「当前设备」卡
     （页头徽标/驱动版本/GPU 计数不随选择变化） */
  function _renderGpuSelectedCard() {
    var box = $("gpuCards");
    if (!box) return;
    var d = state.gpuStatus;
    if (!d || !d.available) return;
    var g = _gpuSelectedGpu();
    if (!g) return;
    box.innerHTML = "";
    box.appendChild(_buildGpuCardFresh(g, d));
    box.classList.toggle("is-single", true);
  }

  function applyGpuStatus(d) {
    state.gpuStatus = d;
    var box = $("gpuCards");
    if (!box) return;
    // 可用性状态（§13-14：正常显示"采集正常"，异常显示"不可用"+原因）
    var stateEl = $("gpuPageState");
    if (stateEl) {
      ui.setStatusBadge(stateEl, d.available ? "online" : "offline",
        d.available ? "采集正常" : "不可用");
      var reasonEl = $("gpuUnavailReason");
      if (reasonEl) {
        reasonEl.textContent = d.available ? "" : (d.reason || "nvidia-smi 不可用");
        reasonEl.style.display = d.available ? "none" : "";
      }
    }
    var gpus = d.available ? (d.gpus || []) : [];
    box.innerHTML = "";
    if (!gpus.length) {
      var empty = document.createElement("div");
      empty.className = "empty-state";
      empty.style.gridColumn = "1/-1";
      var ic = document.createElement("div");
      ic.className = "empty-icon";
      ic.innerHTML = LM.icons.get("emptyGauge");
      var tt = document.createElement("div");
      tt.className = "empty-title";
      tt.textContent = "无 GPU";
      var dd = document.createElement("div");
      dd.className = "empty-desc";
      dd.textContent = d.available ? "尚未采集到 GPU 样本。" : (d.reason || "GPU 监控不可用。");
      empty.appendChild(ic);
      empty.appendChild(tt);
      empty.appendChild(dd);
      box.appendChild(empty);
      return;
    }
    /* 1.7 Iris 单设备聚焦：解析选中设备并收敛 gpuVisible ——
       所有图表 / 进程表据此过滤为单设备数据。 */
    state.gpuSelectedUuid = _gpuResolveSelectedUuid(gpus, d.gpu_uuids_monitored || []);
    _gpuApplySingleVisible(gpus);
    box.appendChild(_buildGpuCardFresh(_gpuSelectedGpu(), d));
    // ---- 驱动版本 + GPU 计数（页头右侧；取首个非空驱动） ----
    var drv = $("gpuDriverVer");
    if (drv) {
      var dv = null;
      gpus.forEach(function (g) { if (g.driver_version && !dv) dv = g.driver_version; });
      if (dv) {
        drv.textContent = "驱动 " + dv;
        drv.style.display = "";
      } else {
        drv.style.display = "none";
      }
    }
    var cnt = $("gpuGpuCount");
    if (cnt) {
      cnt.textContent = gpus.length + " 张 GPU";
      cnt.style.display = "";
    }
    // ---- 1.1 GPU 进程（只读；WDDM 下 used_memory 常 null -> --） ----
    renderGpuProcesses(d.processes || []);
    renderGpuPick(d.detected || [], d.gpu_uuids_monitored || []);
    // 1.7 Iris：仅渲染选中设备的单卡 → 始终整行单卡；同步选择器高亮
    box.classList.toggle("is-single", true);
    syncGpuCardPick();
    _updateGpuSelNotes();
    // Round-6：概览「GPU 状态」改由 /api/overview 统一驱动（renderOvGpu）。
    // overview 尚未首载时由 /api/gpu/status bootstrap 填充概览迷你卡（GPU 页
    // 用独立的 gpuCards/gpuPageState，不受影响）；首载后不再覆写。
    if (!ovLoaded) renderGpuOverviewSummary(d);
  }

  /* Round-4 GPU 进程（§143-176）：
     - 只读（不结束进程）；列 = 应用 / PID / GPU / 显存占用；
     - 应用列 basename 为主，完整路径走 title tooltip（不撑爆表）；
     - 类型列删（nvidia-smi 580 compute-apps 无 type 字段，实测报 "not a valid field"）；
     - 排序 GPU -> 显存降序 -> PID；跟随 GPU selector 过滤（未选中的卡不显示其进程）；
     - >20 进程默认 20 + 「显示全部 N 个」；
     - 显存 N/A -> "不可用"（绝不 0 MiB）；整列 N/A 时弱化 + 表头说明；
     - 无内部 vertical scroll（.table-flat 语义，页面外层滚动）；
     - ≤760px 由 CSS 把每行转 2 列 definition grid（path ellipsis，可点展开）。 */
  var GPU_PROC_LIMIT = 20;
  function _procBasename(name) {
    if (!name) return "";
    var n = String(name).replace(/\\/g, "/");
    var i = n.lastIndexOf("/");
    return i >= 0 ? n.slice(i + 1) : n;
  }
  function renderGpuProcesses(processes) {
    var box = $("gpuProc");
    if (!box) return;
    box.innerHTML = "";
    var empty = document.createElement("div");
    empty.className = "gpu-proc-empty";
    empty.textContent = "当前设备无 GPU 进程（或 WDDM 下未报告）";

    var gpus = (state.gpuStatus && state.gpuStatus.gpus) || [];
    var detected = (state.gpuStatus && state.gpuStatus.detected) || [];
    var uuidTo = {};
    detected.forEach(function (g) {
      if (g.uuid != null) uuidTo[g.uuid] = { index: g.index, name: g.name };
    });
    gpus.forEach(function (g) {
      if (g.uuid != null && !uuidTo[g.uuid]) uuidTo[g.uuid] = { index: g.index, name: g.name };
    });

    // 跟随 GPU selector：未选中的卡不显示其进程；无选中信息时全显示
    var selOn = {};
    var anySel = false;
    Object.keys(state.gpuVisible || {}).forEach(function (u) {
      anySel = true;
      selOn[u] = state.gpuVisible[u] !== false;
    });
    var rows = (processes || []).filter(function (p) {
      if (!anySel) return true;
      var uu = p.gpu_uuid;
      if (uu == null) return true;
      return selOn[uu] !== false;
    }).map(function (p) {
      var info = (p.gpu_uuid != null && uuidTo[p.gpu_uuid]) || {};
      return {
        pid: p.pid,
        name: p.process_name || "[未知进程]",
        idx: info.index == null ? 999 : info.index,
        gpuName: info.name || "",
        gpuLabel: info.index == null ? "--" : "GPU " + info.index,
        mem: p.used_memory_mb,
      };
    });
    rows.sort(function (a, b) {
      if (a.idx !== b.idx) return a.idx - b.idx;
      var ma = a.mem == null ? -1 : a.mem, mb = b.mem == null ? -1 : b.mem;
      if (ma !== mb) return mb - ma;
      return a.pid - b.pid;
    });
    var allNa = rows.length > 0 && rows.every(function (r) { return r.mem == null; });

    // 1.7 Iris：运行模型标题提示——选中设备进程数（单设备聚焦）
    var hintEl = $("gpuProcHint");
    if (hintEl) hintEl.textContent = rows.length ? ("选中设备 · " + rows.length + " 个进程") : "";

    if (!rows.length) { box.appendChild(empty); return; }

    // 桌面表格（≤760px 由 CSS 转卡片；无内部滚动）
    var table = document.createElement("table");
    table.className = "table-full gpu-proc-table";
    table.style.width = "100%";
    var thead = document.createElement("thead");
    var hrow = document.createElement("tr");
    var memTh = "显存占用" + (allNa ? " <span class='stat-hint'>（该模式未报告）</span>" : "");
    hrow.innerHTML =
      "<th>应用</th><th>PID</th><th>GPU</th><th>" + memTh + "</th>";
    thead.appendChild(hrow);
    table.appendChild(thead);
    var tbody = document.createElement("tbody");
    var showAll = !!state.gpuProcShowAll;
    var shown = showAll ? rows : rows.slice(0, GPU_PROC_LIMIT);
    shown.forEach(function (r) {
      var tr = document.createElement("tr");
      var memTxt = r.mem == null ? "不可用" : (r.mem / 1024).toFixed(2) + " GiB";
      var memTip = r.mem == null ? "该 GPU/驱动（WDDM）未报告此进程显存占用" : "";
      // data-label 供 mobile Process Card 的 CSS ::before 显示字段名（§218-227）
      tr.innerHTML =
        "<td class='proc-app' title='" + (r.name).replace(/'/g, "&#39;") + "'>" + _procBasename(r.name) + "</td>" +
        "<td class='tnum' data-label='PID'>" + F.formatInt(r.pid) + "</td>" +
        "<td data-label='GPU'" + (r.gpuName ? " title='" + r.gpuName.replace(/'/g, "&#39;") + "'" : "") + ">" + r.gpuLabel + "</td>" +
        "<td class='tnum" + (r.mem == null ? " dim" : "") + "' data-label='显存占用'" + (memTip ? " title='" + memTip + "'" : "") + ">" + memTxt + "</td>";
      // mobile：卡头（应用 basename）点击展开完整路径（path ellipsis 点击展开，§218-227）
      var appCell = tr.querySelector(".proc-app");
      var base = _procBasename(r.name);
      if (appCell && base !== r.name) {
        appCell.addEventListener("click", function () {
          var expanded = appCell.textContent !== r.name;
          appCell.textContent = expanded ? r.name : base;
          appCell.style.whiteSpace = expanded ? "normal" : "nowrap";
          appCell.style.wordBreak = expanded ? "break-all" : "normal";
        });
      }
      tbody.appendChild(tr);
    });
    table.appendChild(tbody);
    box.appendChild(table);

    // 底部说明（WDDM 整列不可用时）+ 显示全部
    var foot = document.createElement("div");
    foot.className = "gpu-proc-foot";
    if (allNa) {
      var note = document.createElement("span");
      note.className = "stat-hint";
      note.textContent = "Windows 桌面（WDDM）下，GPU 进程显存占用常不报告；此为正常现象，非 0。";
      foot.appendChild(note);
    }
    if (rows.length > GPU_PROC_LIMIT) {
      var more = document.createElement("button");
      more.type = "button";
      more.className = "btn small subtle gpu-proc-more";
      more.textContent = showAll ? "收起" : ("显示全部 " + rows.length + " 个");
      more.addEventListener("click", function () {
        state.gpuProcShowAll = !state.gpuProcShowAll;
        renderGpuProcesses(state.gpuStatus ? (state.gpuStatus.processes || []) : []);
      });
      foot.appendChild(more);
    }
    if (foot.children.length) box.appendChild(foot);
  }

  /* ---- 1.7 Iris：最近请求（/api/perf/requests，服务级数据，不区分 GPU 设备） ----
   * 复用 .gpu-proc + .gpu-proc-table 包装样式（desktop 表格 / ≤760px CSS 自动转卡片，
   * td 带 data-label 供 mobile ::before 字段名）；缺失值一律 F.NA（"--"）。
   * 仅进入页面时刷新（registerPage），不加 2s 轮询——请求落库后约 2s 内可见。 */
  function loadGpuRecentRequests() {
    var box = $("gpuReqWrap");
    var hint = $("gpuReqHint");
    if (!box) return;
    if (hint) hint.textContent = "服务级数据（不区分 GPU 设备）";
    api.get("/api/perf/requests?limit=20").then(function (d) {
      _renderGpuRequests(box, hint, (d && d.requests) || []);
    }).catch(function (e) {
      box.innerHTML = "";
      box.appendChild(_gpuListEmpty("无法加载最近请求", (e && e.message) || "请求失败"));
      if (hint) hint.textContent = "加载失败";
    });
  }

  function _gpuListEmpty(title, desc) {
    var empty = document.createElement("div");
    empty.className = "gpu-proc-empty";
    empty.textContent = title + (desc ? ("——" + desc) : "");
    return empty;
  }

  function _renderGpuRequests(box, hint, rows) {
    box.innerHTML = "";
    if (!rows.length) {
      box.appendChild(_gpuListEmpty("暂无请求历史", "请求完成后约 2s 内落库"));
      if (hint) hint.textContent = "暂无请求历史";
      return;
    }
    if (hint) hint.textContent = "最近 " + rows.length + " 条 · 服务级数据（不区分 GPU 设备）";
    var table = document.createElement("table");
    table.className = "table-full gpu-proc-table";
    table.style.width = "100%";
    var thead = document.createElement("thead");
    var hrow = document.createElement("tr");
    hrow.innerHTML = "<th>时间</th><th>输入</th><th>输出</th><th>生成速度</th><th>首 Token</th><th>结束原因</th>";
    thead.appendChild(hrow);
    table.appendChild(thead);
    var tbody = document.createElement("tbody");
    rows.forEach(function (r) {
      var tr = document.createElement("tr");
      var t = r.start_ts != null ? F.formatClock(r.start_ts) : F.NA;
      var tTip = r.start_ts != null ? F.formatDateTime(r.start_ts) : "";
      var spd = r.decode_tok_s != null ? F.formatTps(r.decode_tok_s) + " tok/s" : F.NA;
      var ft = r.first_token_s != null ? Number(r.first_token_s).toFixed(2) + " s" : F.NA;
      // data-label 供 mobile 卡片行的 CSS ::before 显示字段名（与 GPU 进程表同机制）
      tr.innerHTML =
        "<td class='tnum' data-label='时间'" + (tTip ? " title='" + tTip + "'" : "") + ">" + t + "</td>" +
        "<td class='tnum' data-label='输入'>" + F.formatTokenCount(r.prompt_tokens) + "</td>" +
        "<td class='tnum' data-label='输出'>" + F.formatTokenCount(r.output_tokens) + "</td>" +
        "<td class='tnum' data-label='生成速度'>" + spd + "</td>" +
        "<td class='tnum' data-label='首 Token'>" + ft + "</td>" +
        "<td data-label='结束原因'>" + (r.finish || F.NA) + "</td>";
      tbody.appendChild(tr);
    });
    table.appendChild(tbody);
    box.appendChild(table);
  }

  /* ---- 1.7 Iris：设备级事件（/api/events?category=GPU） ----
   * 后端事件按采集域（GPU）分类：gpu_unavailable / gpu_available 等，
   * 不按单卡 UUID 细分——标题 hint 如实说明，不假装按卡过滤。 */
  function loadGpuEvents() {
    var box = $("gpuEventsWrap");
    var hint = $("gpuEventsHint");
    if (!box) return;
    if (hint) hint.textContent = "GPU 采集域事件（不按单卡细分）";
    api.get("/api/events?category=GPU&limit=20").then(function (d) {
      _renderGpuEvents(box, hint, (d && d.events) || []);
    }).catch(function (e) {
      box.innerHTML = "";
      box.appendChild(_gpuListEmpty("无法加载 GPU 事件", (e && e.message) || "请求失败"));
      if (hint) hint.textContent = "加载失败";
    });
  }

  function _renderGpuEvents(box, hint, rows) {
    box.innerHTML = "";
    if (!rows.length) {
      box.appendChild(_gpuListEmpty("暂无 GPU 事件", "采集中断 / 恢复等 GPU 事件将出现在这里"));
      if (hint) hint.textContent = "暂无 GPU 事件";
      return;
    }
    if (hint) hint.textContent = "GPU 采集域事件（不按单卡细分）· 最近 " + rows.length + " 条";
    var table = document.createElement("table");
    table.className = "table-full gpu-proc-table";
    table.style.width = "100%";
    var thead = document.createElement("thead");
    var hrow = document.createElement("tr");
    hrow.innerHTML = "<th>时间</th><th>事件</th><th>来源</th>";
    thead.appendChild(hrow);
    table.appendChild(thead);
    var tbody = document.createElement("tbody");
    rows.forEach(function (ev) {
      var tr = document.createElement("tr");
      var t = ev.timestamp != null ? F.formatClock(ev.timestamp) : F.NA;
      var tTip = ev.timestamp != null ? F.formatDateTime(ev.timestamp) : "";
      var title = ev.display_title || ev.event_type || F.NA;
      var src = ev.display_source || ev.source || F.NA;
      tr.innerHTML =
        "<td class='tnum' data-label='时间'" + (tTip ? " title='" + tTip + "'" : "") + ">" + t + "</td>" +
        "<td data-label='事件' title='" + String(ev.event_type || "").replace(/'/g, "&#39;") + "'>" + title + "</td>" +
        "<td data-label='来源'>" + src + "</td>";
      tbody.appendChild(tr);
    });
    table.appendChild(tbody);
    box.appendChild(table);
  }

  /* Overview 页 GPU 摘要（迷你卡 4 指标 + 详情链接；
 与 GPU 页同一数据源 /api/gpu/status） */
  function renderGpuOverviewSummary(d) {
    var stateEl = $("ovGpuState");
    var lineEl = $("ovGpuLine");
    var grid = $("ovGpuMini");
    if (!stateEl || !lineEl) return;
    if (!d.available) {
      // 1.2.1：连续 >=5 次不可用才切「不可用」（计数在 refreshGpuStatus）；
      // 之前保留最后成功的迷你卡数据
      if (!LM.poll.streakReached("gpu")) return;
      ui.setStatusBadge(stateEl, "offline", "不可用");
      lineEl.textContent = d.reason || "nvidia-smi 不可用";
      if (grid) grid.innerHTML = "";
      return;
    }
    LM.poll.streakOk("gpu");
    var gpus = d.gpus || [];
    ui.setStatusBadge(stateEl, "online", gpus.length + " 张 GPU");
    if (!gpus.length) {
      lineEl.textContent = "可用，暂无样本。";
      if (grid) grid.innerHTML = "";
      return;
    }
    lineEl.textContent = "";
    if (!grid) return;
    grid.innerHTML = "";
    gpus.forEach(function (g) {
      var card = document.createElement("div");
      card.className = "gpu-mini";
      var head = document.createElement("div");
      head.className = "gpu-mini-head2";
      var idx = document.createElement("span");
      idx.className = "gm-idx";
      idx.textContent = "GPU " + (g.index == null ? "?" : g.index);
      var name = document.createElement("span");
      name.className = "gm-name";
      name.textContent = g.name || "";
      name.title = g.name || "";
      head.appendChild(idx);
      head.appendChild(name);
      // 1.6 阶段一·修复8：单卡陈旧标注（与 GPU 页同 3×poll_interval 阈值）
      if (g.sample_timestamp != null && d.poll_interval_seconds) {
        var mAge = Date.now() / 1000 - g.sample_timestamp;
        if (mAge > 3 * d.poll_interval_seconds) {
          var mb = document.createElement("span");
          mb.className = "gpu-stale";
          mb.textContent = "已过期";
          mb.title = "最近一次成功采样在 " + Math.round(mAge) + " 秒前（显示最后已知值）。";
          head.appendChild(mb);
        }
      }
      card.appendChild(head);

      // BUG-D：N/A 传感器显示 "--"（不画 0）
      var vramText = (g.memory_used_mb == null || g.memory_total_mb == null) ? F.NA :
        (g.memory_used_mb / 1024).toFixed(1) + " / " + (g.memory_total_mb / 1024).toFixed(1) + " GiB";
      var items = [
        ["GPU 利用率", g.utilization_percent == null ? F.NA : F.formatPercent(g.utilization_percent, 0)],
        ["显存占用", vramText],
        ["温度", F.formatTemp(g.temperature_c)],
        ["功耗", F.formatPower(g.power_draw_w)],
      ];
      var metrics = document.createElement("div");
      metrics.className = "gm-metrics";
      items.forEach(function (it) {
        var m = document.createElement("div");
        m.className = "gm-metric";
        var k = document.createElement("div");
        k.className = "k";
        k.textContent = it[0];
        var v = document.createElement("div");
        v.className = "v" + (it[1] === F.NA ? " dim" : "");
        v.textContent = it[1];
        m.appendChild(k);
        m.appendChild(v);
        metrics.appendChild(m);
      });
      card.appendChild(metrics);
      grid.appendChild(card);
    });
  }

  // 1.6 步骤三：卡片 ↔ gpuPick 选中态联动——未勾选的卡淡化（曲线也不画它），
  // 勾选/监控中的卡保持常亮形成对比。未监控卡默认淡化（无实时数据，画出来是误导）。
  function syncGpuCardPick() {
    var box = $("gpuCards");
    if (!box) return;
    var kids = box.children;
    for (var i = 0; i < kids.length; i++) {
      var u = kids[i].dataset ? kids[i].dataset.uuid : null;
      if (u) kids[i].classList.toggle("is-off", state.gpuVisible[u] === false);
    }
  }

  function renderGpuPick(detected, monitored) {
    var box = $("gpuPick");
    if (!box) return;
    var sig = JSON.stringify((detected || []).map(function (g) { return g.uuid + "|" + g.index; })) +
      "#" + JSON.stringify(monitored || []);
    if (sig === state.gpuPickSig && box.children.length) return; // UI-002：未变不重建
    state.gpuPickSig = sig;
    box.innerHTML = "";
    if (!detected || !detected.length) {
      box.style.display = "none";
      return;
    }
    box.style.display = "";
    // device_uuids 非空 = 只监控指定卡；检测到但未监控的卡打"未监控"标记
    // （chip 变暗 + 名称后缀 + tooltip 说明），仍可见可点选（Settings 改选后生效）。
    var monSet = {};
    (monitored || []).forEach(function (u) { monSet[u] = true; });
    var monFilterOn = (monitored || []).length > 0;
    detected.forEach(function (g) {
      var unmon = monFilterOn && !monSet[g.uuid];
      // 1.7 Iris 单选：checked = 当前选中设备；未监控卡默认不选中
      // （无实时数据，画曲线是误导）；用户可点选切换查看其历史。
      var sel = (state.gpuSelectedUuid === g.uuid);
      if (state.gpuVisible[g.uuid] === undefined) state.gpuVisible[g.uuid] = sel;
      // Fluent Check Chip——保留原生 checkbox 语义/键盘访问，
      // 视觉为可点击 chip；完整名称 +UUID 走 title tooltip。
      var label = document.createElement("label");
      label.className = "check-chip" + (sel ? " on" : "") + (unmon ? " unmonitored" : "");
      label.dataset.uuid = g.uuid;
      var cb = document.createElement("input");
      cb.type = "checkbox";
      cb.checked = sel;
      cb.addEventListener("change", function () {
        // 1.7 Iris 单选：取消选中项无效（强制回选）；点选其它 = 切换设备
        if (!cb.checked) { cb.checked = true; return; }
        state.gpuSelectedUuid = g.uuid;
        var labs = box.querySelectorAll("label.check-chip");
        for (var i = 0; i < labs.length; i++) {
          var uu = labs[i].dataset.uuid;
          var on = (uu === g.uuid);
          labs[i].classList.toggle("on", on);
          var c = labs[i].querySelector("input[type=checkbox]");
          if (c) c.checked = on;
          if (uu != null) state.gpuVisible[uu] = on; // visible 收敛为单选
        }
        syncGpuCardPick();        // 卡片高亮（现在只剩选中卡，恒常亮）
        _renderGpuSelectedCard(); // 当前设备卡随选择切换
        _updateGpuSelNotes();     // 趋势图标题「当前设备」备注
        redrawGpuCharts();        // 趋势图 → 单设备曲线
        renderGpuProcesses(state.gpuStatus ? (state.gpuStatus.processes || []) : []);
      });
      label.appendChild(cb);
      var tick = document.createElement("span");
      tick.className = "chip-tick";
      tick.textContent = "\u2713"; // 视觉勾选（原生 checkbox 提供语义）
      label.appendChild(tick);
      // Round-4 §67-75：chip 用短名（去 NVIDIA/Tesla 前缀），完整名 + UUID 走 tooltip
      var short = gpuShortName(g.name);
      var txt = document.createElement("span");
      txt.className = "chip-text";
      txt.textContent = "GPU " + (g.index == null ? "?" : g.index) +
        (short ? " \u00B7 " + short : "") + (unmon ? " \u00B7 \u672A\u76D1\u63A7" : "");
      label.appendChild(txt);
      var tipParts = ["GPU " + (g.index == null ? "?" : g.index)];
      if (g.name) tipParts.push(g.name);
      if (g.uuid) tipParts.push("UUID " + g.uuid);
      if (unmon) tipParts.push("未选中监控（在设置的 GPU 筛选中取消勾选的历史卡，无实时数据）");
      label.title = tipParts.join("\n");
      box.appendChild(label);
    });
  }

  function redrawGpuCharts() {
    charts.renderGpuUtilChart("chartGpuUtilBox", "chartGpuUtil", state.gpuLive, state.gpuVisible);
    charts.renderGpuPowerChart("chartGpuPowerBox", "chartGpuPower", state.gpuLive, state.gpuVisible);
    charts.renderGpuTempChart("chartGpuTempBox", "chartGpuTemp", state.gpuLive, state.gpuVisible);
    // Round-4 更多趋势（折叠区）：容器 0 高时 chart() 懒初始化自动跳过，展开后 ResizeObserver 补 resize
    charts.renderGpuFanChart("chartGpuFanBox", "chartGpuFan", state.gpuLive, state.gpuVisible);
    charts.renderGpuClockChart("chartGpuClockBox", "chartGpuClock", state.gpuLive, state.gpuVisible);
  }

  function applyGpuLive(d) {
    state.gpuLive = d;
    // 1.7 Iris 单设备聚焦：新卡默认「未选中」（选中由 /api/gpu/status 解析，
    // 监控优先）；此处不持久化空选中猜测——避免覆盖监控优先策略
    var sel = state.gpuSelectedUuid;
    (d.gpus || []).forEach(function (g) {
      if (state.gpuVisible[g.uuid] === undefined) {
        state.gpuVisible[g.uuid] = (sel != null && g.uuid === sel);
      }
    });
    redrawGpuCharts();
  }

  function renderGpuEnergy(d) {
    var box = $("gpuEnergy");
    if (!box) return;
    box.innerHTML = "";
    var gpus = (d && d.gpus) || [];
    var today = new Date();
    var key = today.getFullYear() + "-" + String(today.getMonth() + 1).padStart(2, "0") + "-" +
      String(today.getDate()).padStart(2, "0");
    var any = false;
    gpus.forEach(function (g) {
      var day = (g.days || []).filter(function (x) { return x.date === key; })[0];
      var shortName = gpuShortName(g.name);
      var label = (g.index != null ? "GPU " + g.index + " " : "") + (shortName ? shortName + " - " : "");
      // Round-4 §122-131：无功耗遥测（power 恒 N/A）的卡绝不显示"今日能耗 0Wh"，
      // 改显"不可估算（无功耗遥测）"；power_available 由后端给出（任一日有功耗采样）。
      if (!g.power_available) {
        any = true;
        var row = document.createElement("div");
        row.className = "energy-row";
        var k = document.createElement("span");
        k.className = "k";
        k.textContent = label + "今日能耗（估算）";
        k.title = "该 GPU 未报告功耗遥测（power.draw 不可用），能耗无法积分估算。";
        var v = document.createElement("span");
        v.className = "v dim";
        v.textContent = "不可估算";
        row.appendChild(k);
        row.appendChild(v);
        box.appendChild(row);
        return;
      }
      if (!day || day.energy_wh == null) return;
      any = true;
      var row2 = document.createElement("div");
      row2.className = "energy-row";
      var k2 = document.createElement("span");
      k2.className = "k";
      k2.textContent = label + "今日能耗（估算）";
      var v2 = document.createElement("span");
      v2.className = "v";
      v2.textContent = F.formatEnergy(day.energy_wh);
      row2.appendChild(k2);
      row2.appendChild(v2);
      box.appendChild(row2);
    });
    if (!any) {
      var empty = document.createElement("div");
      empty.className = "empty-state";
      var ic = document.createElement("div");
      ic.className = "empty-icon";
      ic.innerHTML = LM.icons.get("emptyGauge");
      var tt = document.createElement("div");
      tt.className = "empty-title";
      tt.textContent = "无能耗数据";
      var dd = document.createElement("div");
      dd.className = "empty-desc";
      dd.textContent = "根据采样功耗随时间积分估算，仅供参考。首个样本采集后显示。";
      empty.appendChild(ic);
      empty.appendChild(tt);
      empty.appendChild(dd);
      box.appendChild(empty);
    }
  }

  /* 1.5.0 B8：GPU 多日能耗趋势（近 30 日，按日跨卡求和 energy_wh）。
     无任何卡有功耗遥测（power_available 全 false）时传空 -> 空态覆盖层
     （与今日能耗卡「不可估算」同口径，不把 0Wh 画成真实数据）。 */
  function renderGpuEnergyTrend(d) {
    var byDate = {};
    var anyPower = false;
    var gpus = (d && d.gpus) || [];
    gpus.forEach(function (g) {
      if (g.power_available) anyPower = true;
      (g.days || []).forEach(function (day) {
        if (day.energy_wh == null) return;
        byDate[day.date] = (byDate[day.date] || 0) + day.energy_wh;
      });
    });
    var points = Object.keys(byDate).sort().map(function (dt) {
      return { date: dt, wh: Math.round(byDate[dt] * 1000) / 1000 };
    });
    charts.renderEnergyTrendChart("chartGpuEnergyBox", "chartGpuEnergy", anyPower ? points : []);
  }

  /* ================= MTP（Performance 页；AUDIT-DATA-002 单一来源） ================= */
  /* Overview「Draft Token 接受率」三态（1.1.4 精修 §35，绝不恒 "--"）：
     MTP 启用 + 有样本 -> "78.5%"；MTP 未启用 -> "未启用"；启用但今日暂无样本 -> "暂无样本"。
     能力位来自 /api/runtime capabilities.mtp（state.mtpCapable）；样本来自 /api/mtp。
     注意：/api/mtp 返回 accept_rate 即代表 MTP 启用且有数据（不依赖 capabilities 是否已加载）。 */
  function renderOvMtpRate() {
    var m = state.mtp;
    if (!m) return;
    // Round-6：概览页 MTP 接受率改由 /api/overview 统一驱动（renderOvInference）。
    // overview 已加载后，legacy /api/mtp 轮询不再覆写（避免两数据源互相打架）。
    if (ovLoaded) return;
    var text;
    if (m.accept_rate != null) {
      // 有样本 = MTP 启用且已产生 draft（capabilities 尚未到达也能正确显示百分比）
      text = F.formatPercent(m.accept_rate);
    } else if (state.mtpCapable) {
      text = "暂无样本";
    } else {
      text = "未启用";
    }
    setStatValue("ovMtpRate", text);
    var el = $("ovMtpRate");
    if (el) el.classList.toggle("dim", text === "未启用" || text === "暂无样本");
  }

  /* MTP 启用判定（§113：综合 slot.speculative / speculative.types / MTP metrics，
     不只 draft_total>0）。*/
  function mtpEnabled() {
    if (state.mtpCapable) return true;
    var slots = state.slotsData && state.slotsData.slots;
    if (slots) {
      for (var i = 0; i < slots.length; i++) {
        var s = slots[i];
        if (s.speculative) return true;
        var st = s.params && s.params["speculative.types"];
        if (st && st !== "none" && st !== "") return true;
      }
    }
    return false;
  }

  /* ================= Round-6 概览页（/api/overview 只读聚合端点驱动） =================
   一次请求返回 service / usage_today / inference / system / gpus / integrity / attention
   各域摘要。前端按域独立渲染与错误隔离（单域不可用只影响该 Section）。
   - 竞态：gen 自增，响应回来时 gen 已变则丢弃（慢响应不覆盖新数据）。
   - loading 语义：首轮为占位 "--"（非 0）；后续失败保留上次值。
   - attention 只消费后端聚合好的 item（不重新发明健康判断）。 */
  var ovData = null;      // 最近一次 /api/overview 完整响应
  var ovGen = 0;          // 竞态代号（每次请求自增）
  var ovLoaded = false;   // 是否已取到首份数据（决定 loading 占位）

  function refreshOverview() {
    ovGen++;
    var gen = ovGen;
    return api.get("/api/overview")
      .then(function (d) {
        if (gen !== ovGen) return; // 已有更新的请求
        ovData = d;
        ovLoaded = true;
        // 1.5.0 C9：renderOvMtpRate 在 ovLoaded 后丢弃 /api/mtp 输出
        // （Round-6 起概览 MTP 接受率由 /api/overview 驱动）——首载后停
        // "mtp" 轮询，不再任意页每 2s 空转。
        LM.poll.pause("mtp");
        renderOverview(d);
      })
      .catch(function (e) {
        if (gen !== ovGen) return;
        console.warn("overview failed:", e.message || e);
        // 首屏失败：保留占位；后续失败：保留上次值（不清屏）。
        // 1.2.1：GPU 连续 >=5 次不可用时，概览 GPU 迷你卡同步切「不可用」
        //（后端整体不可达时 /api/overview 也持续失败，这里兜底切换状态）。
        if (LM.poll.streakReached("gpu")) {
          var st = $("ovGpuState");
          if (st) {
            ui.setStatusBadge(st, "offline", "不可用");
            var line = $("ovGpuLine"); if (line) line.textContent = "GPU 采集异常";
            var grid = $("ovGpuMini"); if (grid) grid.innerHTML = "";
            var unav = $("ovGpuUnavailable");
            if (unav) { unav.hidden = false; unav.textContent = "GPU 采集异常：连续多次采集失败"; }
          }
        }
      });
  }

  /* 服务状态卡（就绪 / 不可达 / 监测异常 + 上下文窗口 / 并发 Slot / 模态）。
     注意：全局「检测中 / 模型加载中」状态由 /api/status 的 applyStatus 驱动（更细粒度，
     含模型加载中间态）；/api/overview 的服务状态用于右侧元信息。 */
  function renderOvService(s) {
    if (!s) return;
    // 服务卡右侧元信息（上下文窗口 / 并发 Slot / 模态）
    var ctxEl = $("ovContext");
    if (ctxEl) {
      if (s.context_window != null) {
        ctxEl.textContent = F.formatTokenCount(s.context_window);
        ctxEl.title = String(s.context_window).replace(/\B(?=(\d{3})+(?!\d))/g, ",");
      } else { ctxEl.textContent = F.NA; ctxEl.title = ""; }
    }
    var slotsEl = $("ovSlots");
    if (slotsEl) slotsEl.textContent = (s.model && s.model.total_slots != null) ? String(s.model.total_slots) : F.NA;
    var modalEl = $("ovModal");
    if (modalEl) {
      var m = s.model || {};
      var parts = [];
      if (m.vision_supported) parts.push("视觉");
      if (m.video_supported) parts.push("视频");
      if (m.audio_supported) parts.push("音频");
      modalEl.textContent = parts.length ? parts.join(" · ") : "文本";
    }
    // 1.6 步骤三：页头详情区——引擎版本 / 模型文件全路径（长路径省略号 + title）
    var evEl = $("ovEngineVersion");
    if (evEl) {
      var bi = (s.model && s.model.build_info) || "";
      evEl.textContent = bi || F.NA;
      evEl.title = bi || "";
    }
    var mfEl = $("ovModelFile");
    if (mfEl) {
      var mf = (s.model && s.model.model_file_name) || "";
      mfEl.textContent = mf || F.NA;
      mfEl.title = mf || "";
    }
    // 最近成功采样时间（规格：页头第一眼；未成功采样前隐藏）
    // 1.6 项2：主显示取最近成功采样（last_success_at，回退旧字段 last_update），
    // tooltip 区分四时刻：最近检查/最近成功采样/最近有效样本/最近成功写入
    var lsWrap = $("ovLastSampleWrap"), lsEl = $("ovLastSample");
    if (lsWrap && lsEl) {
      // 1.6 阶段一·修复1：按"字段存在性"而非"值非 null"判断——last_success_at
      // 显式为 null = 本服务尚未成功采样（切到 B 后不得把旧 A 的 last_update
      // 漏进来当 B 的"最近成功采样"）；仅后端完全无此字段（旧版本）才回退
      var lsTs = ("last_success_at" in s) ? s.last_success_at : s.last_update;
      if (lsTs) {
        lsEl.textContent = F.formatTime(lsTs);
        var fmtTs = function (v) { return v != null ? F.formatTime(v) : "--"; };
        lsWrap.title = "最近检查：" + fmtTs(s.last_attempt_at)
          + "\n最近成功采样：" + fmtTs(s.last_success_at)
          + "\n最近有效样本：" + fmtTs(s.sample_timestamp)
          + "\n最近成功写入：" + fmtTs(s.last_persisted_at);
        lsWrap.hidden = false;
      } else {
        lsWrap.hidden = true;
      }
    }
  }


  /* 今日用量（6 指标：总量/实际计算 大数字 + 输入/缓存复用/输出/缓存复用率）。 */
  function renderOvUsage(u) {
    if (!u) return;
    setStatValue("ovTodayLogical", F.formatTokenCount(u.logical_tokens));
    setFullTip("ovTodayLogical", u.logical_tokens);
    setStatValue("ovTodayCompute", F.formatTokenCount(u.compute_tokens));
    setFullTip("ovTodayCompute", u.compute_tokens);
    setStatValue("ovTodayPrompt", F.formatTokenCount(u.prompt_tokens));
    setFullTip("ovTodayPrompt", u.prompt_tokens);
    setStatValue("ovTodayCached", F.formatTokenCount(u.cached_tokens));
    setFullTip("ovTodayCached", u.cached_tokens);
    setStatValue("ovTodayOutput", F.formatTokenCount(u.output_tokens));
    setFullTip("ovTodayOutput", u.output_tokens);
    // 缓存复用率：分母 0 -> None -> "--"（不显示 0%）
    setStatValue("ovTodayCacheRate", u.cache_reuse_rate_percent != null
      ? F.formatPercent(u.cache_reuse_rate_percent) : F.NA);
    // 1.6 阶段三：构成比例条——输入/缓存复用/输出 占 Token 总量的百分比（堆叠条+图例）
    var total = u.logical_tokens || 0;
    var compEl = $("ovTodayComp");
    if (compEl) {
      if (total > 0) {
        compEl.hidden = false;
        var segs = [
          ["ovCompPrompt", "ovCompPromptPct", u.prompt_tokens || 0, "输入"],
          ["ovCompCached", "ovCompCachedPct", u.cached_tokens || 0, "缓存复用"],
          ["ovCompOutput", "ovCompOutputPct", u.output_tokens || 0, "输出"],
        ];
        segs.forEach(function (s) {
          var pct = (s[2] / total) * 100;
          var el = $(s[0]);
          if (el) {
            el.style.width = pct.toFixed(1) + "%";
            el.title = s[3] + " " + F.formatTokenCount(s[2]) + "（" + pct.toFixed(1) + "%）";
          }
          var pctEl = $(s[1]);
          if (pctEl) pctEl.textContent = pct.toFixed(1) + "%";
        });
      } else {
        compEl.hidden = true;
      }
    }
  }

  /* 推理状态（1.6 步骤三）：当前阶段（第一眼）+ Prompt/Decode 双速度。
     阶段优先级：activity_state（Strata=reading/queued/generating/
     active_unknown_phase/draining；llama.cpp=prompt/decode/idle）>
     requests_processing 推导 > 未知；data-phase 驱动 CSS 突出
     （输入处理突出 Prefill、生成突出 Decode）。
     TPS 三态（绝不混淆 0 与不可用）：unavailable -> "--"；
     idle -> "0 tok/s" + 上次速度及时间标注；active -> "N tok/s"。 */
  var _OV_PHASE_LABELS = {
    // Strata 词汇
    reading: "处理 Prompt", queued: "排队中", generating: "生成中",
    active_unknown_phase: "思考中", draining: "生成中",
    // llama.cpp 词汇（unknown 不映射 -> 回退 requests 推导）
    prompt: "处理 Prompt", decode: "生成中", idle: "空闲",
  };
  function renderOvInference(i) {
    if (!i) return;
    _ovTps("ovPromptTps", "ovPromptTpsSub", i.prompt_tps);
    _ovTps("ovDecodeTps", "ovDecodeTpsSub", i.decode_tps);
    var panel = $("ovInferencePanel"), big = $("ovPhaseBig");
    if (panel && big) {
      var phase = "unknown", label = "状态未知";
      if (i.online === false) {
        label = "服务不可达";
      } else if (i.activity && _OV_PHASE_LABELS[i.activity.state]) {
        // activity 为对象 {active,state,phase,confidence}（双 provider 同源）
        label = _OV_PHASE_LABELS[i.activity.state];
        phase = (i.activity.state === "reading" || i.activity.state === "prompt") ? "prompt"
          : (i.activity.state === "generating" || i.activity.state === "decode"
             || i.activity.state === "active_unknown_phase"
             || i.activity.state === "draining") ? "decode" : "none";
      } else if (i.requests_processing != null) {
        // 双源都失败（activity 缺失/unknown）：按运行请求数推导
        if (i.requests_processing > 0) { phase = "decode"; label = "处理中"; }
        else { phase = "none"; label = "空闲"; }
      }
      panel.setAttribute("data-phase", phase);
      // 1.6 阶段四：横向关键指标条同步 data-phase（活动阶段突出跟随 TPS 数字新居）
      var strip = $("ovMetricsStrip");
      if (strip) strip.setAttribute("data-phase", phase);
      big.textContent = label;
    }
  }
  function _ovTps(valId, subId, d) {
    var el = $(valId), sub = $(subId);
    if (!el) return;
    if (!d) { el.textContent = F.NA; el.classList.add("dim"); if (sub) sub.hidden = true; return; }
    if (d.display === "active") {
      el.textContent = F.formatTps(d.value) + " tok/s";
      el.classList.remove("dim");
      if (sub) sub.hidden = true;
    } else if (d.display === "idle") {
      el.textContent = "0 tok/s";
      el.classList.remove("dim");
      if (sub) {
        // 1.6 步骤三：空闲时标注上一次速度与距今时间（规格「上一次速度明确
        // 标注时间」；后端 last_seconds_ago 基于 monotonic，无时区问题）。
        // 具体标注优先于后端通用提示（后者恒为「当前无对应推理活动」）
        var lastAnno = (d.last_value != null)
          ? "上一次 " + F.formatTps(d.last_value) + " tok/s"
            + (d.last_seconds_ago != null ? " · " + F.formatAgo(Math.max(1, Math.round(d.last_seconds_ago))) : "")
          : "";
        sub.textContent = lastAnno || d.tip || "当前无对应推理活动";
        sub.hidden = false;
      }
    } else { // unavailable
      el.textContent = F.NA;
      el.classList.add("dim");
      if (sub) sub.hidden = true;
    }
  }

  /* 1.6 步骤三：主区下方紧凑一行——运行中 / 排队 / 上下文已用与上限 /
     草稿接受率 / 统计窗口。上下文 = 条形占比 + hover 精确值；草稿接受率
     副标说明来源与分母；统计窗口说明速率口径（实时差分，非窗口均值）。 */
  function renderOvCompact(i) {
    if (!i) return;
    setStatValue("ovRequestsProcessing", i.requests_processing != null ? F.formatInt(i.requests_processing) : F.NA);
    setStatValue("ovRequestsDeferred", i.requests_deferred != null ? F.formatInt(i.requests_deferred) : F.NA);
    // 1.6 阶段三（推理资源动态展示）：运行中 >0 accent 高亮、排队 >0 warning 高亮
    var procStat = $("ovProcStat"), defStat = $("ovDeferredStat");
    if (procStat) procStat.classList.toggle("stat-hot", (i.requests_processing || 0) > 0);
    if (defStat) defStat.classList.toggle("stat-warm", (i.requests_deferred || 0) > 0);
    // 1.6 阶段四（推理资源）：KV Cache 使用率——llama.cpp 0~1 gauge → 百分比；
    // 1.6 阶段三：无来源（null）→ 整格隐藏（不再恒显 "--"）
    var kvEl = $("ovKvUsage"), kvStat = $("ovKvStat");
    if (kvEl) {
      var kv = i.kv_cache_usage_ratio;
      if (kv != null && isFinite(kv)) {
        kvEl.textContent = F.formatPercent(kv * 100);
        kvEl.title = "精确值：" + F.formatPercent(kv * 100) + "（KV Cache 使用率）";
        kvEl.classList.remove("dim");
        if (kvStat) kvStat.hidden = false;
      } else {
        kvEl.textContent = F.NA;
        kvEl.title = "当前后端未提供 KV Cache 指标（无该数据源）";
        kvEl.classList.add("dim");
        if (kvStat) kvStat.hidden = true;
      }
    }
    // 上下文已用 / 上限（条形占比；data-level：<70 accent / ≥70 warning / ≥90 error）
    var ccEl = $("ovCurrentContext"), barEl = $("ovContextBarFill"), ccSub = $("ovCurrentContextSub");
    if (ccEl) {
      // §12-③：显示视图统一 _ovContextView 纯函数（pct/阈值 85/95 →
      // low/mid/high；floor 显示 99.99%；Tooltip 精确整数+剩余）
      var v = _ovContextView(i.current_context);
      ccEl.textContent = v.text;
      ccEl.title = v.title;
      if (barEl) {
        barEl.style.width = v.barWidth;
        barEl.setAttribute("data-level", v.dataLevel);
      }
      if (ccSub) { ccSub.textContent = v.sub; ccSub.hidden = v.subHidden; }
    }
    // 草稿接受率（MTP）四态 + 来源/分母说明（规格：说明来源和分母）
    var mtpEl = $("ovMtpRate"), mtpSub = $("ovMtpSub");
    if (mtpEl) {
      var mtp = i.mtp || {};
      var text, dim = false;
      if (mtp.state === "value") { text = F.formatPercent(mtp.accept_rate); }
      else if (mtp.state === "disabled") { text = "未启用"; dim = true; }
      else if (mtp.state === "no_data") { text = "暂无数据"; dim = true; }
      else { text = F.NA; dim = true; }
      mtpEl.textContent = text;
      mtpEl.classList.toggle("dim", dim);
      // 1.6 阶段三：无数据源（unavailable）→ 整格隐藏；disabled/no_data 保留（有意义的状态）
      var mtpStat = $("ovMtpStat");
      if (mtpStat) mtpStat.hidden = mtp.state === "unavailable";
      if (mtpSub) {
        // 规格：说明接受率来源和分母——有真实分子/分母时直接给数字
        var expl = "";
        if (mtp.state === "value" && mtp.draft_tokens > 0) {
          expl = "今日累计 · 接受 " + F.formatTokenCount(mtp.accepted_tokens)
            + " / 草稿 " + F.formatTokenCount(mtp.draft_tokens);
        } else if (mtp.state !== "unavailable") {
          expl = "今日累计 · 接受 ÷ 草稿";
        }
        mtpSub.textContent = expl;
        mtpSub.hidden = !expl;
      }
    }
    // 统计窗口（速率口径说明；离线 -> 服务不可达）
    var swEl = $("ovStatWindow"), swSub = $("ovStatWindowSub");
    if (swEl) {
      if (i.online === false) {
        swEl.textContent = "服务不可达 · 下方为最后成功采样";
        swEl.classList.add("dim");
        if (swSub) swSub.hidden = true;
      } else {
        swEl.classList.remove("dim");
        // 后端 window_label：Strata=「引擎实时速率」；llama.cpp=「采样窗口 Ns」
        swEl.textContent = i.window_label || "实时";
        if (swSub) { swSub.textContent = "相邻采样差分，非窗口均值"; swSub.hidden = false; }
      }
    }
  }

  /* 主机状态（6 指标：CPU / 内存 / 磁盘 I/O / 网络 / 监测组件功耗 / 系统运行时间）。
     数据来自 system 域（与 /api/system/status 同源）；组件功耗部分数据注明。 */
  function renderOvSystem(s) {
    // 1.6 阶段三（离线数据源标注）：主机采集离线时面板头注明（NA 即"无最近成功采样"）
    var hostLine = $("ovHostLine");
    if (hostLine) hostLine.textContent = (!s || !s.available) ? "系统采集离线 · 指标不可用" : "";
    if (!s || !s.available) {
      ["ovHostCpu","ovHostMem","ovHostUptime"].forEach(function (id) { setStatValue(id, F.NA); });
      var dr = $("ovHostDiskR"), dw = $("ovHostDiskW"), nr = $("ovHostNetR"), nw = $("ovHostNetW");
      if (dr) dr.textContent = "↓ --"; if (dw) dw.textContent = "↑ --";
      if (nr) nr.textContent = "↓ --"; if (nw) nw.textContent = "↑ --";
      setStatValue("ovHostPower", F.NA);
      return;
    }
    if (s.cpu && s.cpu.usage_percent != null) {
      setStatValue("ovHostCpu", F.formatPercent(s.cpu.usage_percent, 0));
      var csub = $("ovHostCpuSub");
      if (csub) { csub.textContent = s.cpu.temperature_c != null ? F.formatTemp(s.cpu.temperature_c) : ""; csub.hidden = !csub.textContent; }
    }
    if (s.memory) {
      if (s.memory.usage_percent != null) setStatValue("ovHostMem", F.formatPercent(s.memory.usage_percent, 0));
      var msub = $("ovHostMemSub");
      if (msub) {
        msub.textContent = (s.memory.used_bytes != null && s.memory.total_bytes != null)
          ? F.formatMemory(s.memory.used_bytes) + " / " + F.formatMemory(s.memory.total_bytes) : "";
        msub.hidden = !msub.textContent;
      }
    }
    if (s.disk) { _ovDual("ovHostDiskR", "ovHostDiskW", s.disk.read_bps, s.disk.write_bps, "读", "写"); }
    if (s.network) { _ovDual("ovHostNetR", "ovHostNetW", s.network.rx_bps, s.network.tx_bps, "收", "发"); }
    // 监测组件功耗（部分组件可读取时注明；全不可用 -> "不可用"，绝不 0W / --）
    var pw = s.power || {};
    var pwEl = $("ovHostPower");
    if (pw.monitored_components_w != null) {
      setStatValue("ovHostPower", F.formatPower(pw.monitored_components_w));
      var psub = $("ovHostPowerSub");
      if (psub) {
        var txt = (pw.components_present || 0) + " 个组件可读取";
        psub.textContent = txt; psub.hidden = !txt;
      }
    } else {
      pwEl.textContent = "不可用"; pwEl.classList.add("dim");
      var psub2 = $("ovHostPowerSub"); if (psub2) psub2.hidden = true;
    }
    if (s.uptime_seconds != null) setStatValue("ovHostUptime", F.formatDuration(s.uptime_seconds));
  }
  /* 双行速率（↓/↑），null -> "--"。与 system.js 的 _dual 同语义。 */
  function _ovDual(idA, idB, va, vb, la, lb) {
    function one(id, v) {
      var el = $(id); if (!el) return;
      if (v == null) { el.textContent = (idA === id ? "↓ " : "↑ ") + F.NA; el.classList.add("dim"); }
      else { el.textContent = (idA === id ? "↓ " : "↑ ") + F.formatBytes(v) + "/s"; el.classList.remove("dim"); }
    }
    one(idA, va); one(idB, vb);
  }

  /* GPU 状态（1.6 步骤三）：每卡一行，固定列序 名称/显存/负载/温度/功耗。
     稳定设备顺序（index 优先、uuid 兜底——数值变化时行序不变）；
     传感器未上报 -> 短横线 + hover 原因，不当 0；功耗/温度同理。 */
  function renderOvGpu(g) {
    var stateEl = $("ovGpuState"), lineEl = $("ovGpuLine");
    var grid = $("ovGpuMini"), unav = $("ovGpuUnavailable");
    if (!stateEl || !grid) return;
    if (!g || !g.available) {
      // 1.2.1：连续 >=5 次不可用才切「不可用」（计数在 refreshGpuStatus）；
      // 之前保留最后成功的行数据
      if (!LM.poll.streakReached("gpu")) return;
      ui.setStatusBadge(stateEl, "offline", "不可用");
      if (lineEl) lineEl.textContent = (g && g.reason) ? g.reason : "nvidia-smi 不可用";
      grid.innerHTML = "";
      if (unav) { unav.hidden = false; unav.textContent = "GPU 采集异常：" + ((g && g.reason) || "nvidia-smi 不可用"); }
      return;
    }
    LM.poll.streakOk("gpu");
    var list = (g.gpus || []).slice();
    // 稳定设备顺序：index 优先，缺失者排后用 uuid 字典序（规格：行序稳定）
    list.sort(function (a, b) {
      var ai = (a.index == null) ? Number.MAX_SAFE_INTEGER : a.index;
      var bi = (b.index == null) ? Number.MAX_SAFE_INTEGER : b.index;
      if (ai !== bi) return ai - bi;
      return String(a.uuid || "").localeCompare(String(b.uuid || ""));
    });
    ui.setStatusBadge(stateEl, "online", g.count + " 张 GPU");
    if (lineEl) lineEl.textContent = "";
    if (unav) unav.hidden = true;
    if (!list.length) { grid.innerHTML = ""; if (lineEl) lineEl.textContent = "可用，暂无样本。"; return; }
    grid.innerHTML = "";
    list.forEach(function (gp) {
      var row = document.createElement("div");
      row.className = "ov-gpu-row";
      var name = document.createElement("span");
      name.className = "gr-name";
      var short = gpuShortName(gp.name);
      name.textContent = "GPU " + (gp.index == null ? "?" : gp.index) + " · " + (short || gp.name || "");
      name.title = (gp.name || "") + (gp.uuid ? " · " + gp.uuid : "");
      row.appendChild(name);
      var vram = (gp.memory_used_mb == null || gp.memory_total_mb == null) ? null :
        (gp.memory_used_mb / 1024).toFixed(1) + " / " + (gp.memory_total_mb / 1024).toFixed(1) + " GiB";
      var cells = [
        [vram, "显存传感器未上报"],
        [gp.utilization_percent == null ? null : F.formatPercent(gp.utilization_percent, 0), "利用率未上报"],
        [gp.temperature_c == null ? null : F.formatTemp(gp.temperature_c), "温度传感器未上报"],
        // 功耗不支持 -> 短横线 + 原因（不显示 0W）
        [gp.power_draw_w == null ? null : F.formatPower(gp.power_draw_w), "功耗传感器未上报"],
      ];
      cells.forEach(function (c) {
        var cell = document.createElement("span");
        cell.className = "gr-cell" + (c[0] == null ? " dim" : "");
        cell.textContent = c[0] == null ? "--" : c[0];
        if (c[1]) cell.title = c[1];
        row.appendChild(cell);
      });
      grid.appendChild(row);
    });
  }

  /* 监测完整性（5 指标：覆盖率 / 今日缺口 / Token 数据风险 / 数据库状态 / 最后采样）。 */
  function renderOvIntegrity(it) {
    if (!it) return;
    // 今日采集覆盖率（颜色来自状态模型：≥99.9 ok / ≥95 warn / 否则 bad）
    var covEl = $("dqCoverage");
    if (covEl) {
      var cov = it.coverage_percent;
      covEl.textContent = cov == null ? F.NA : F.formatPercent(cov);
      covEl.className = "stat-value mid" + (cov == null ? "" : " " + (cov >= 99.9 ? "ok" : cov >= 95 ? "warn" : "bad"));
    }
    // 今日缺口（次值：无已知 Token 丢失 / N 个可能存在 Token 丢失）
    var gapsEl = $("dqGapsToday");
    if (gapsEl) {
      var gc = it.gap_count_today || 0;
      gapsEl.textContent = DQ.gapValueText(gc);
      gapsEl.className = "stat-value mid " + (gc === 0 ? "ok" : it.possible_token_loss ? "bad" : "warn");
    }
    var lossEl = $("dqLossToday");
    if (lossEl) lossEl.textContent = gc === 0 ? "无已知 Token 丢失" : "可能存在 Token 丢失";
    // Token 数据风险（无已知风险 / 可能丢失 / 时间归属不确定）
    var riskEl = $("dqTokenRisk");
    if (riskEl) {
      var r = it.token_risk || "none";
      riskEl.textContent = r === "lost" ? "可能丢失" : r === "time_uncertain" ? "时间归属不确定" : "无已知风险";
      riskEl.setAttribute("data-tone", r === "lost" ? "bad" : r === "time_uncertain" ? "warn" : "ok");
    }
    // 数据库状态（正常 / 只读兼容模式 / 只读 / 异常 + 次值；只读兼容给出 Schema 版本对照）
    var dbEl = $("dqDb");
    if (dbEl) {
      var ds = it.db_status || "normal";
      var dbText = { normal: "正常", readonly_compat: "只读兼容模式", readonly: "只读", abnormal: "异常" }[ds] || "正常";
      dbEl.textContent = dbText;
      dbEl.setAttribute("data-tone", ds === "abnormal" ? "bad" : (ds === "readonly" || ds === "readonly_compat") ? "warn" : "ok");
    }
    var dbHint = $("dqDbHint");
    if (dbHint) dbHint.textContent = it.db_secondary || "";
    // 最后采样（刚刚 + 次值 HH:MM:SS）
    var lsEl = $("dqLastSample");
    if (lsEl) {
      if (it.last_sample_seconds_ago != null) lsEl.textContent = F.formatAgo(it.last_sample_seconds_ago);
      else lsEl.textContent = F.NA;
    }
    var lsTs = $("dqLastSampleTs");
    if (lsTs) lsTs.textContent = it.last_sample_ts ? F.formatTime(it.last_sample_ts) : "";
    // 1.6 步骤三：摘要行常显（覆盖率 + 今日缺口）；异常自动展开明细、
    // 恢复自动收起（仅状态翻转时动作，不与用户手动开合对抗）
    var brief = $("ovIntegrityBrief");
    if (brief) {
      brief.textContent = "覆盖率 " + (it.coverage_percent == null ? F.NA : F.formatPercent(it.coverage_percent))
        + " · 今日缺口 " + DQ.gapValueText(it.gap_count_today || 0);
    }
    var det = $("ovIntegrityDetails");
    if (det) {
      var abnormal = (it.coverage_percent != null && it.coverage_percent < 95)
        || (it.token_risk && it.token_risk !== "none")
        || (it.db_status && it.db_status !== "normal");
      var was = det.getAttribute("data-abnormal") === "1";
      det.setAttribute("data-abnormal", abnormal ? "1" : "0");
      if (was !== abnormal) det.open = abnormal;
    }
  }

  /* 渲染整份 /api/overview（各域独立；任一域缺失只影响对应 Section）。 */
  function renderOverview(d) {
    renderOvService(d.service);
    renderOvUsage(d.usage_today);
    renderOvInference(d.inference);
    renderOvCompact(d.inference);
    renderOvSystem(d.system);
    renderOvGpu(d.gpus);
    renderOvIntegrity(d.integrity);
    renderOvAttention(d.attention);
  }

  /* 1.5.0 阶段四（B1）+ 1.6 步骤三：监测提醒——摘要行常显（最新严重度 +
     标题 + 总数），列表默认收起、按需展开（规格「一条摘要可展开」；避免与
     服务卡/页底重复同一故障）。items 来自 build_attention_items
     （severity error>warning>info 排序、前 3 条、total_count/remaining/
     hidden）。hidden 或总数 0 → 整块隐藏；展开状态跨渲染保持。 */
  function renderOvAttention(att) {
    var sec = $("ovAttentionSection");
    var list = $("ovAttentionList");
    var brief = $("ovAttentionBrief");
    var toggle = $("ovAttentionToggle");
    if (!sec || !list) return;
    var items = (att && att.items) || [];
    var total = (att && att.total_count) || items.length;
    if (!att || att.hidden || !total) { sec.hidden = true; return; }
    sec.hidden = false;
    // 摘要行：最新（最严重）条目标题 + 总数；hover 给完整文案
    if (brief) {
      var first = items[0] || {};
      var sevLabel = { error: "错误", warning: "警告", info: "提示" }[first.severity] || "提示";
      brief.textContent = (first.title || "存在监测异常") + " 等 " + total + " 项";
      brief.title = "最新：" + sevLabel + " · " + (first.title || "")
        + (first.subtitle ? " — " + first.subtitle : "");
    }
    list.innerHTML = "";
    items.forEach(function (it) {
      var sev = it.severity === "error" || it.severity === "warning" ? it.severity : "info";
      var row = document.createElement("div");
      row.className = "attention-item sev-" + sev;
      // 1.6 步骤三：提醒可点击跳转监控历史——保留当前范围与筛选（定位条件不重置）
      row.setAttribute("role", "button");
      row.tabIndex = 0;
      row.title = "在监控历史中查看（保留当前范围与筛选）";
      var dot = document.createElement("span"); dot.className = "attention-dot";
      var body = document.createElement("div"); body.className = "attention-body";
      var title = document.createElement("div"); title.className = "attention-title";
      title.textContent = it.title || "";
      body.appendChild(title);
      if (it.subtitle) {
        var sub = document.createElement("div"); sub.className = "attention-sub";
        sub.textContent = it.subtitle;
        body.appendChild(sub);
      }
      row.appendChild(dot); row.appendChild(body);
      list.appendChild(row);
    });
    var remaining = att.remaining || 0;
    if (remaining > 0) {
      var more = document.createElement("div");
      more.className = "attention-more";
      more.textContent = "还有 " + remaining + " 项提醒，详见监测历史。";
      // 1.6 步骤三：同样可点击跳转（保留定位条件）
      more.setAttribute("role", "button");
      more.tabIndex = 0;
      more.title = "在监控历史中查看其余提醒（保留当前范围与筛选）";
      list.appendChild(more);
    }
    // 展开/收起按钮文案与 aria 状态同步（点击处理见下方委托监听）
    if (toggle) {
      var open = !list.hidden;
      toggle.textContent = open ? "收起" : "展开";
      toggle.setAttribute("aria-expanded", open ? "true" : "false");
    }
  }

  /* 1.6 步骤三：概览页交互——详情收纳 / 提醒列表展开（document 级委托：
     不依赖元素出现时机；<a href="#"> 键盘 Enter 同样触发 click）。 */
  document.addEventListener("click", function (ev) {
    var t = ev.target;
    if (!t || !t.closest) return;
    var attToggle = t.closest("#ovAttentionToggle");
    if (attToggle) {
      ev.preventDefault();
      var list = $("ovAttentionList");
      if (list) {
        list.hidden = !list.hidden;
        attToggle.textContent = list.hidden ? "展开" : "收起";
        attToggle.setAttribute("aria-expanded", list.hidden ? "false" : "true");
      }
      return;
    }
    // 1.6 步骤三：提醒条目/「还有 N 项」点击跳转监控历史——state.historyRange 与
    // 缺口/事件筛选保持不变（定位条件保留），registerPage("history") 按当前条件重拉。
    var attItem = t.closest(".attention-item, .attention-more");
    if (attItem && attItem.closest("#ovAttentionSection")) {
      LM.nav.showPage("history");
      return;
    }
    var detToggle = t.closest("#ovDetailsToggle");
    if (detToggle) {
      ev.preventDefault();
      var det = $("ovDetails");
      if (det) {
        var open = det.hidden;
        det.hidden = !open;
        detToggle.setAttribute("aria-expanded", open ? "true" : "false");
        detToggle.textContent = open ? "收起详情 ▴" : "详情 ▾";
      }
    }
  });

  /* 1.6 步骤三：提醒条目键盘可达（role=button + tabindex=0；Enter/Space 等价点击）。 */
  document.addEventListener("keydown", function (ev) {
    if (ev.key !== "Enter" && ev.key !== " " && ev.key !== "Spacebar") return;
    var t = ev.target;
    if (!t || !t.closest) return;
    var item = t.closest(".attention-item, .attention-more");
    if (item && item.closest("#ovAttentionSection")) {
      ev.preventDefault();
      LM.nav.showPage("history");
    }
  });

  /* MTP 范围视图（Round 5 §84：范围控制整个 Section——Summary + 趋势 + 位置同源）。
     d = /api/mtp/range 响应（summary + days + positions）。 */
  function applyMtpRange(d) {
    state.mtpData = d;
    var s = d.summary || {};
    var hasSample = (s.draft_tokens || 0) > 0;
    var enabled = mtpEnabled();
    // 状态注脚（§110-§112 三态）
    var note = $("mtpStateNote");
    if (note) {
      if (!enabled) {
        note.hidden = false;
        note.textContent = "MTP 未启用 · 当前运行配置未启用 Multi-Token Prediction Draft。";
      } else if (!hasSample) {
        note.hidden = false;
        note.textContent = "MTP 已启用 · 暂无 Draft 样本。";
      } else {
        note.hidden = true;
      }
    }
    // 6 项 Summary（§91）：接受率 / Draft Token / 已接受 / 验证步数 /
    //   平均 Draft 长度 / 平均接受长度。分母 0 -> 暂无样本（不 0%）。
    setStatValue("mtpAcceptRate", s.accept_rate != null ? F.formatPercent(s.accept_rate) : (enabled && !hasSample ? "暂无样本" : F.NA));
    setStatValue("mtpDraft", F.formatTokenCount(s.draft_tokens || 0));
    setStatValue("mtpAccepted", F.formatTokenCount(s.accepted_tokens || 0));
    setStatValue("mtpSeqs", F.formatTokenCount(s.verification_steps || 0));
    setStatValue("mtpAvgDraft", s.avg_draft_length != null ? s.avg_draft_length.toFixed(2) + " Token/步" : F.NA);
    setStatValue("mtpAvgAccepted", s.avg_accepted_length != null ? s.avg_accepted_length.toFixed(2) + " Token/步" : F.NA);
    // 趋势 + 位置（同范围）。1.5.0 B10：趋势按粒度分桶（日/周/月），位置图
    //   是整段求和、无粒度维度，直接用原始 positions。
    charts.renderMtpChart("chartMtpBox", "chartMtp", bucketMtpDays(d.days || [], state.mtpGran));
    charts.renderMtpPosChart("chartMtpPosBox", "chartMtpPos", d.positions || []);
    // 子标题随范围 + 粒度
    var sub = $("mtpTrendSub");
    if (sub) sub.textContent = rangeTrendLabel(d.range) + granSuffix(state.mtpGran);
    var psub = $("mtpPosSub");
    if (psub) psub.textContent = rangeTrendLabel(d.range);
  }

  function rangeTrendLabel(range) {
    if (range === "today") return "今天";
    if (range === "7") return "近 7 天";
    if (range === "30") return "近 30 天";
    if (range === "all") return "全部";
    return "按天";
  }

  /* 1.5.0 B10：MTP 趋势聚合粒度（日/周/月）。周=周一起始、标签取周首日
     YYYY-MM-DD（与逐日轴同格式）；月=YYYY-MM。聚合口径与 /api/mtp/range
     逐日行一致：draft/accepted 求和，accept_rate = accepted/draft*100
     （draft=0 -> null，图上断线不插 0）。纯前端分桶——切换粒度不重新取数。 */
  function _mtpWeekStart(dateStr) {
    var dt = new Date(String(dateStr) + "T00:00:00");
    if (isNaN(dt.getTime())) return String(dateStr).slice(0, 10);
    var dow = (dt.getDay() + 6) % 7; // 周一=0
    dt.setDate(dt.getDate() - dow);
    return dt.getFullYear() + "-" + String(dt.getMonth() + 1).padStart(2, "0") + "-" + String(dt.getDate()).padStart(2, "0");
  }

  function bucketMtpDays(rows, gran) {
    var g = gran || "day";
    if (g === "day") return rows;
    var buckets = {};
    var order = [];
    (rows || []).forEach(function (r) {
      if (!r || !r.date) return;
      var key = g === "month" ? String(r.date).slice(0, 7) : _mtpWeekStart(r.date);
      if (!buckets[key]) { buckets[key] = { date: key, draft: 0, accepted: 0 }; order.push(key); }
      buckets[key].draft += r.draft || 0;
      buckets[key].accepted += r.accepted || 0;
    });
    return order.map(function (k) {
      var b = buckets[k];
      return {
        date: b.date, draft: b.draft, accepted: b.accepted,
        accept_rate: b.draft > 0 ? b.accepted / b.draft * 100.0 : null,
      };
    });
  }

  function granSuffix(gran) {
    if (gran === "week") return " · 按周";
    if (gran === "month") return " · 按月";
    return "";
  }

  function refreshMtpRange() {
    var base = "/api/mtp/range";
    var q;
    if (state.mtpRange === "all") q = "?all=true";
    else if (state.mtpRange === "today") q = "";
    else q = "?days=" + state.mtpRange;
    return api.get(base + q)
      .then(applyMtpRange)
      .catch(function (e) { console.warn("mtp range failed:", e.message || e); });
  }

  /* applyMtp：/api/mtp（今日）——仅驱动 Overview 摘要三态（性能页 MTP Section
     已由 /api/mtp/range 独立驱动，避免两套数据打架）。*/
  function applyMtp(d) {
    state.mtp = d;
    state.mtpPositions = d.positions || [];
    renderOvMtpRate(); // Overview 摘要（三态）
  }

  /* ================= 1.3.3 实时主入口（§12/§21/§22/§23） =================
     单一轮询任务 "realtime"（前台 1s，2s 超时，no-store）驱动性能页
     "当前状态"区块 + 新鲜度 badge。竞态防护（§23）：迟到旧响应
     （sample_timestamp 更旧，或同时间戳但 sequence 更小）不覆盖新数据。
     失败时保留上次数据（stale），由新鲜度 badge 标注延迟状态——
     stale 的 active 绝不翻 idle（§15：活动状态只由后端权威判定）。 */
  function refreshRealtime() {
    return api.realtime("/api/realtime")
      .then(function (d) {
        if (!d || !d.freshness) return;
        var prev = state.realtime;
        if (prev && prev.freshness) {
          var newTs = d.freshness.sample_timestamp || 0;
          var prevTs = prev.freshness.sample_timestamp || 0;
          if (newTs < prevTs) return;                    // 旧响应迟到 -> 丢弃
          if (newTs === prevTs && (d.sequence || 0) < (prev.sequence || 0)) return;
        }
        state.realtime = d;
        LM.poll.streakOk("realtime");
        renderRealtime(d);
      })
      .catch(function (e) {
        console.warn("realtime failed:", e.message || e);
        LM.poll.streakFail("realtime");
        // 保留上次数据；badge 反映失败 streak（状态未知/数据延迟）
        renderFreshnessBadge();
      });
  }

  /* 1.3.6（§8）：统一活动状态 -> 中文标签（与后端 unified_activity 同一规范化
     数据；unknown 绝不显示为空闲）。服务生命周期（loading/unloaded）与请求
     活动分别表示：state 为生命周期态时直接显示生命周期标签。 */
  var _STRATA_STATE_LABELS = {
    unknown: "状态未知", unloaded: "未加载", loading: "加载中",
    idle: "空闲", queued: "排队中", reading: "处理 Prompt",
    generating: "生成中", active_unknown_phase: "处理中",
    draining: "收尾中"
  };
  function _strataStateLabel(act) {
    if (act.state && _STRATA_STATE_LABELS[act.state]) {
      return _STRATA_STATE_LABELS[act.state];
    }
    return act.active ? "处理中" : "空闲";
  }

  /* 1.6 阶段四：引擎原始 phase 字符串中文化（Strata /metrics live.phase 与
     /status phase 为英文自由文本，如 "thinking"/"writing a tool ..."）。
     精确表 + 前缀族；未知 phase 回落状态标签（必为中文）；原始串进
     stPhase 的 title 供悬停核对（_phaseLabel 纯函数，check_frontend 单测）。 */
  var _ENGINE_PHASE_LABELS = {
    thinking: "思考中", generating: "生成中", decode: "生成中",
    reading: "处理 Prompt", prefill: "处理 Prompt", prompt: "处理 Prompt",
    queued: "排队中", draining: "收尾中", finalizing: "收尾中",
    idle: "空闲"
  };
  function _phaseLabel(act) {
    var raw = String((act && act.phase) || "").trim();
    if (!raw) return _strataStateLabel(act);
    var lower = raw.toLowerCase();
    if (_ENGINE_PHASE_LABELS[lower]) return _ENGINE_PHASE_LABELS[lower];
    if (lower.indexOf("think") === 0) return "思考中";
    if (lower.indexOf("tool") === 0 || lower.indexOf("writing") === 0) return "工具调用";
    if (lower.indexOf("read") === 0 || lower.indexOf("prefill") === 0) return "处理 Prompt";
    if (lower.indexOf("generat") === 0 || lower.indexOf("decod") === 0) return "生成中";
    if (lower.indexOf("final") === 0 || lower.indexOf("wrap") === 0
        || lower.indexOf("summar") === 0) return "收尾中";
    return _strataStateLabel(act);
  }

  /* 1.3.6（§16/§17）：最新请求首 Token 耗时——从 request_lifecycle 取最近
     准入请求的 first_engine_token_s（服务器侧口径，非客户端端到端 TTFT）。
     无跟踪请求/无值 -> --（不伪造 0）。 */
  function _stFirstToken(lifecycle) {
    var reqs = (lifecycle && lifecycle.requests) || {};
    var best = null;
    for (var rid in reqs) {
      var r = reqs[rid];
      if (!r || r.first_engine_token_s == null) continue;
      var key = (r.admitted_at != null) ? r.admitted_at
        : ((r.queued_at != null) ? r.queued_at : -1);
      if (best === null || key >= best.key) best = { key: key, v: r.first_engine_token_s };
    }
    if (best !== null) {
      _stText("stFirstToken", (best.v < 10 ? best.v.toFixed(2) : best.v.toFixed(1)) + " s");
      var fh = $("stFirstTokenHint");
      if (fh) fh.textContent = "服务器侧口径";
    } else {
      _stText("stFirstToken", null);
      var fh2 = $("stFirstTokenHint");
      if (fh2) fh2.textContent = "";
    }
  }

  function renderRealtime(d) {
    renderFreshnessBadge();
    var act = d.activity || {};
    var th = d.throughput || {};
    var tok = d.tokens || {};
    var provider = state.provider;
    if (provider === "strata") {
      // G 段当前值（1s 节奏；会话缓存/请求/硬件/运行时长仍由 strataLive 驱动）
      // 1.3.6（§8）：当前阶段用统一活动判定标签（与后端同一规范化数据）；
      // phase 为引擎上报原始字符串时优先显示
      // 1.3.7 S3：非活跃（idle/unknown/生命周期态）时不显示引擎原始
      // phase 字符串——空闲时残留的 "writing a tool ..." 会误导用户
      // 1.6 阶段四：活跃时引擎原始 phase 中文化（thinking→思考中等）；
      // 原始串进 title 供悬停核对
      _stText("stPhase", act.active ? _phaseLabel(act) : _strataStateLabel(act));
      var _phaseEl = $("stPhase");
      if (_phaseEl) _phaseEl.title = (act.active && act.phase) ? String(act.phase) : "";
      // 1.3.5：当前 tok/s 按阶段取路由后的值（reading->prompt；generating->decode）
      // 1.3.6（§9-A）：current_*_tps 服务端已优先 Telemetry 引擎报告速率
      var curTps = (act.state === "reading" && th.current_prompt_tps != null)
        ? th.current_prompt_tps : th.current_decode_tps;
      _stText("stTokS", curTps != null ? F.formatTps(curTps) + " tok/s" : null);
      // 1.3.6（§9-A）：标记这是引擎报告的窗口速率（本次实测窗口 2s）
      /* 1.6 阶段四·四时间口径：①采样时刻=页头新鲜度 badge；②最后推理
         活动=/api/throughput last_activity_ts（本副标+进度副标+窗口平均行
         同源）；③引擎运行时长=stUptime；④速率统计窗口=引擎 Ns 窗口提示。 */
      var _lastActTs = (state.throughputData || {}).last_activity_ts;
      var _idleAgo = (_lastActTs != null)
        ? "最后推理 " + F.formatHM(Math.round(_lastActTs)) + "（"
          + F.formatAgo(Math.max(0, Math.round(Date.now() / 1000 - _lastActTs))) + "）"
        : "";
      var tokSHint = $("stTokSHint");
      if (tokSHint) {
        tokSHint.textContent = th.engine_decode_window_s != null
          ? "引擎 " + th.engine_decode_window_s + "s 窗口"
          : (!act.active ? _idleAgo : "");
      }
      _stText("stTokSMean", th.average_decode_tps != null ? F.formatTps(th.average_decode_tps) + " tok/s" : null);
      _stText("stPrefill", th.average_prompt_tps != null ? F.formatTps(th.average_prompt_tps) + " tok/s" : null);
      // 1.3.6（§9-C/§10）：服务整体输出吞吐（Telemetry Counter 差分；
      // null -> --，绝不伪造 0；与单请求引擎速率口径不同，不平均）
      _stText("stAggTps", th.aggregate_output_tps != null
        ? F.formatTps(th.aggregate_output_tps) + " tok/s" : null);
      var aggHint = $("stAggTpsHint");
      if (aggHint) aggHint.textContent = th.aggregate_output_tps != null ? "Counter 差分口径" : "";
      // 1.3.6（§13）：当前请求缓存复用率（当前请求口径，非生命周期累计）
      var prog = d.progress || {};
      if (prog.prompt_tokens != null && prog.prompt_tokens > 0 && prog.reused != null) {
        _stText("stReuse", F.formatPercent((prog.reused / prog.prompt_tokens) * 100, 2));
        var reuseHint = $("stReuseHint");
        if (reuseHint) {
          reuseHint.textContent = "复用 " + F.formatInt(prog.reused) + " / " + F.formatInt(prog.prompt_tokens);
        }
      } else {
        _stText("stReuse", null);
        var reuseHint2 = $("stReuseHint");
        if (reuseHint2) reuseHint2.textContent = "";
      }
      // 1.3.6（§16/§17）：最新请求首 Token 耗时（服务器侧口径）
      _stFirstToken(d.request_lifecycle);
      // 1.6 步骤三：处理中/等待请求数由顶部 KPI（perfProcessing/perfQueued）唯一展示，
      // G 段不再重复（Strata 处理中优先 Telemetry work.active 的语义见 KPI tooltip）
      var gen = tok.generated, max = tok.max_tokens;
      _stText("stProgress", act.active && gen != null && max ? F.formatInt(gen) + " / " + F.formatInt(max)
        : act.active && gen != null ? F.formatInt(gen) : null);
      // 1.3.6（§12）：进度副标——Prompt 处理中显示 Prompt Read 真实进度；
      // 进度不增长 ≠ 空闲（prompt_read 可连续数秒不变，elapsed 持续更新）
      var hint = $("stProgressHint");
      if (hint) {
        var parts = [];
        if (act.active && prog.prompt_read != null && prog.prompt_total) {
          var pct = Math.min(100, (prog.prompt_read / prog.prompt_total) * 100);
          parts.push("Prompt " + F.formatInt(prog.prompt_read) + " / " + F.formatInt(prog.prompt_total)
            + "（" + F.formatPercent(pct) + "）");
        }
        if (act.active && prog.elapsed_s != null) {
          parts.push("已持续 " + Math.round(prog.elapsed_s) + " 秒");
        }
        // 1.6 阶段四：空闲时副标不留白——显示最后推理活动时刻（同速率行副标口径）
        if (!parts.length && !act.active && _idleAgo) parts.push(_idleAgo);
        hint.textContent = parts.join(" · ");
      }
    }
    // 1.6 步骤三：llama.cpp 分支原写「活跃/总 Slot」（rtSlots）——该卡已由顶部 KPI
    // （perfActiveSlots）唯一展示，分支删除；当前序列长度仍由 2s slots 任务驱动。
  }

  /* ================= 数据新鲜度 badge（Page Header 右侧；1.3.3 §15 四态） =================
     实时（<=2s）/ 轻微延迟（2~10s）/ 数据延迟（10~30s）/ 状态未知（>30s 或尚无数据）。
     数据缺失绝不显示成"空闲"。离线 -> "服务器不可用 · 历史值"（保留最近值但标注）。
     数据源：优先 /api/realtime freshness（1s）；未到达时回退 /api/status last_update。 */
  function renderFreshnessBadge() {
    var badge = $("perfFreshness");
    if (!badge) return;
    var dot = badge.querySelector(".fb-dot");
    var text = badge.querySelector(".fb-text");
    if (!dot || !text) return;
    if (state.online === false) {
      badge.hidden = false;
      badge.className = "freshness-badge offline";
      text.textContent = "服务器不可用 · 历史值";
      return;
    }
    var rt = state.realtime;
    if (rt && rt.freshness && rt.freshness.sample_timestamp != null) {
      var ageMs = Math.max(0, Date.now() - rt.freshness.sample_timestamp * 1000);
      var ageS = ageMs / 1000;
      if (ageMs <= 2000) {
        badge.hidden = false;
        badge.className = "freshness-badge live";
        text.textContent = "实时 · " + F.formatAgo(Math.max(1, Math.round(ageS)));
      } else if (ageMs <= 10000) {
        badge.hidden = false;
        badge.className = "freshness-badge slow";
        text.textContent = "轻微延迟 · " + F.formatAgo(ageS);
      } else if (ageMs <= 30000) {
        badge.hidden = false;
        badge.className = "freshness-badge stale";
        text.textContent = "数据延迟 · " + F.formatAgo(ageS);
      } else {
        badge.hidden = false;
        badge.className = "freshness-badge unknown";
        text.textContent = "状态未知 · " + F.formatAgo(ageS);
      }
      return;
    }
    // 回退（/api/realtime 尚未到达）：/api/status 的 last_update
    var interval = state.pollIntervalSec || 2;
    if (state.lastUpdateTs == null) {
      badge.hidden = true;
      return;
    }
    var age = Date.now() / 1000 - state.lastUpdateTs;
    if (age > interval * 3) {
      badge.hidden = false;
      badge.className = "freshness-badge stale";
      text.textContent = "数据延迟 · " + F.formatAgo(age);
    } else {
      badge.hidden = false;
      badge.className = "freshness-badge live";
      text.textContent = "实时 · " + F.formatAgo(age);
    }
  }

  /* ================= 1.5.0 C8：统一新鲜度五态（规格 §218-4） =================
     所有域消费同一判定：fresh（age <= 3x interval）/ delayed（<= 10x）/
     stale（> 10x）/ unavailable（无数据）/ unknown（字段缺失）。
     数据陈旧时保留最后有效值并标注年龄与状态；HTTP 成功 != 数据已更新
     （age 来自后端 source_timestamp/last_update，绝不用当前时间覆盖采样时间）。
     性能页 realtime badge（renderFreshnessBadge）保留其 1s 域四态文案契约
     （实时/轻微延迟/数据延迟/状态未知，固定 2s/10s/30s 阈值）；GPU/历史/
     使用页 badge 收敛到本助手默认 3x/10x 阈值。 */
  var fresh = {
    state: function (ageMs, intervalS) {
      if (ageMs == null || isNaN(ageMs)) return "unavailable";
      if (intervalS == null || !(intervalS > 0)) return "unknown";
      var iv = Math.max(1, intervalS) * 1000;
      if (ageMs <= iv * 3) return "fresh";
      if (ageMs <= iv * 10) return "delayed";
      return "stale";
    },
    label: function (st) {
      return { fresh: "实时", delayed: "延迟", stale: "数据已过期",
               unavailable: "无数据", unknown: "状态未知" }[st] || "状态未知";
    },
    css: function (st) {
      return { fresh: "live", delayed: "slow", stale: "stale",
               unavailable: "offline", unknown: "unknown" }[st] || "unknown";
    },
  };
  LM.fresh = fresh;

  /* 1.5.0 B13：使用页新鲜度 badge（Page Header 右侧）。数据源 /api/status
     last_update（state.lastUpdateTs，全局 status 轮询维护）——图表数据来自
     同一采集器，last_update 陈旧即图表数据陈旧；离线 -> 保留历史值 + 标注。 */
  function renderUsageFreshness() {
    var badge = $("usageFreshness");
    if (!badge) return;
    var text = badge.querySelector(".fb-text");
    if (!text) return;
    var updEl = $("urtUpdated");
    if (state.online === false) {
      badge.hidden = false;
      badge.className = "freshness-badge offline";
      text.textContent = "服务器不可用 · 历史值";
      if (updEl) {
        updEl.hidden = false;
        updEl.textContent = "数据更新：" + (state.lastUpdateTs != null
          ? F.formatAgo(Math.max(0, Date.now() / 1000 - state.lastUpdateTs)) : "--");
      }
      return;
    }
    /* 1.6 风险3：status 正常 ≠ 图表请求成功——usage-summary 失败（超时/5xx）
       时展示失败时刻与"展示上次值"；离线+历史可读已由上一分支覆盖。
       1.7：badge 只承载状态文案，失败时刻移入"数据更新"独立标注 */
    var uf = state.usageFresh;
    if (uf && uf.ok === false && uf.failedAt != null) {
      badge.hidden = false;
      badge.className = "freshness-badge delayed";
      var ft = new Date(uf.failedAt * 1000);
      text.textContent = "用量汇总刷新失败 · 展示上次值";
      if (updEl) {
        updEl.hidden = false;
        updEl.textContent = "数据更新：" + _pad2(ft.getHours()) + ":" +
          _pad2(ft.getMinutes()) + ":" + _pad2(ft.getSeconds()) + "（失败）";
      }
      return;
    }
    if (state.lastUpdateTs == null) {
      badge.hidden = true;
      if (updEl) updEl.hidden = true;
      return;
    }
    var ageS = Math.max(0, Date.now() / 1000 - state.lastUpdateTs);
    var st = fresh.state(ageS * 1000, state.pollIntervalSec || 2);
    badge.hidden = false;
    badge.className = "freshness-badge " + fresh.css(st);
    /* 1.7 任务书 :73：连接状态与数据更新时间分开标注——badge 只承载状态，
       时间入独立标注（原一行合并，状态与时间在同一条上互相挤占） */
    text.textContent = fresh.label(st);
    if (updEl) { updEl.hidden = false; updEl.textContent = "数据更新：" + F.formatAgo(ageS); }
  }

  /* ================= Usage 页：图表 + 每日表 ================= */
  /* ================= 每日明细表（1.1.4 Round 4） =================
  缺失日语义（绝不伪造 0）：daily 行=当天采集器运行过；行缺失=范围内该天
  未开始监测或监测中断。行缺失统一标注"未开始监测"（该天无 daily 记录）。 */
  function _pad2(n) { return (n < 10 ? "0" : "") + n; }
  function _addDays(dateStr, n) {
    var p = dateStr.split("-");
    var d = new Date(+p[0], +p[1] - 1, +p[2] + n);
    return d.getFullYear() + "-" + _pad2(d.getMonth() + 1) + "-" + _pad2(d.getDate());
  }
  /* 生成 [start,end] 闭区间的全部日历日（含端点）；行数上限保护 3660 */
  function _dateSeq(start, end) {
    var out = [], cur = start, guard = 0;
    while (cur && cur <= end && guard < 3660) { out.push(cur); cur = _addDays(cur, 1); guard++; }
    return out;
  }
  /* Round-8 §146-155：Daily 明细双呈现。
  桌面 = 完整 Table；Mobile（≤760）= Day Cards：
  卡头（日期 + Token 总量）+ 核心 4 项 2×2 + Footer（缓存复用率 · 覆盖率 · Gap）。
  一次构建两份 DOM，CSS 按视口切换（不双份轮询、不重复请求）。 */
  function _dailyDayCardHtml(date, r, today) {
    var cov = r ? r.monitoring_coverage_percent : null;
    var covCls = cov == null ? "na" : (cov >= 99.9 ? "cell-ok" : cov >= 95 ? "cell-warn" : "cell-bad");
    var covTxt = cov == null ? F.NA : F.formatPercent(cov);
    var gaps = r ? (r.gap_count || 0) : 0;
    var loss = r ? r.possible_token_loss : false;
    var gapCls = gaps === 0 ? "cell-ok" : (loss ? "cell-bad" : "cell-warn");
    var gapTxt = gaps === 0 ? "无缺口" : (gaps + " 个缺口");
    var p = r ? (r.prompt_tokens || 0) : 0, c = r ? (r.cached_tokens || 0) : 0;
    var crDenom = p + c;
    var cacheTxt = (r && crDenom > 0) ? F.formatPercent(c / crDenom * 100) : F.NA;
    if (!r) {
      var label = today === date ? "今天 · 暂无有效数据" : "未开始监测";
      return "<div class='day-card' data-date='" + date + "'>" +
        "<div class='dc-head'><span class='dc-date'>" + date + "</span>" +
        "<span class='dc-total na'>--</span></div>" +
        "<div class='dc-note'>" + label + "</div></div>";
    }
    return "<div class='day-card' data-date='" + r.date + "'>" +
      "<div class='dc-head'><span class='dc-date'>" + r.date + "</span>" +
      "<span class='dc-total' title='Token 总量'>" + F.formatTokenCount(r.logical_tokens) + "</span></div>" +
      "<div class='dc-grid'>" +
        "<div class='dc-item'><span class='dc-k'>实际计算</span><span class='dc-v'>" + F.formatTokenCount(r.compute_tokens) + "</span></div>" +
        "<div class='dc-item'><span class='dc-k'>输入</span><span class='dc-v'>" + F.formatTokenCount(r.prompt_tokens) + "</span></div>" +
        "<div class='dc-item'><span class='dc-k'>缓存复用</span><span class='dc-v'>" + F.formatTokenCount(r.cached_tokens) + "</span></div>" +
        "<div class='dc-item'><span class='dc-k'>输出</span><span class='dc-v'>" + F.formatTokenCount(r.output_tokens) + "</span></div>" +
      "</div>" +
      "<div class='dc-foot'>" +
        "<span class='dc-f'>缓存复用率 <b>" + cacheTxt + "</b></span>" +
        "<span class='dc-f " + covCls + "'>覆盖率 <b>" + covTxt + "</b></span>" +
        "<span class='dc-f " + gapCls + "'>" + gapTxt + "</span>" +
      "</div></div>";
  }

  function renderDailyTable() {
    var tbody = $("dailyTbody");
    if (!tbody) return;
    var rows = state.dailyData || [];
    var meta = state.dailyRangeMeta;
    var byDate = {};
    rows.forEach(function (r) { byDate[r.date] = r; });
    // 无数据且无范围元数据：单行空态
    if (!rows.length && (!meta || !meta.start_date)) {
      tbody.innerHTML = "<tr><td colspan='9' class='na'>该范围内暂无数据。</td></tr>";
      var dc0 = $("dailyDayCards");
      if (dc0) { dc0.hidden = true; dc0.innerHTML = "<div class='day-card'><div class='dc-note'>该范围内暂无数据。</div></div>"; }
      return;
    }
    var dates = (meta && meta.start_date && meta.end_date)
      ? _dateSeq(meta.start_date, meta.end_date)
      : rows.map(function (r) { return r.date; });
    var today = meta ? meta.today : null;
    var html = "";
    var cardHtml = "";
    dates.forEach(function (date) {
      var r = byDate[date];
      if (!r) {
        // 缺失日：无 daily 行 -> 未开始监测 / 当天暂无有效数据（今天）
        var label = today === date ? "今天 · 暂无有效数据" : "未开始监测";
        html += "<tr class='day-missing' data-date='" + date + "'><td>" + date + "</td>" +
          "<td colspan='8' class='day-missing-note'>" + label + "</td></tr>";
        cardHtml += _dailyDayCardHtml(date, null, today);
        return;
      }
      var cov = r.monitoring_coverage_percent;
      var covTd = cov == null
        ? "<td data-label='采集覆盖率' class='td-group-start na' title='该天无有效监测窗口'>" + F.NA + "</td>"
        : "<td data-label='采集覆盖率' class='td-group-start " + (cov >= 99.9 ? "cell-ok" : cov >= 95 ? "cell-warn" : "cell-bad") + "'>" + F.formatPercent(cov) + "</td>";
      var gaps = r.gap_count || 0;
      var loss = r.possible_token_loss;
      var gapsTd = "<td data-label='缺口' class='" + (gaps === 0 ? "cell-ok" : loss ? "cell-bad" : "cell-warn") + "'>" + gaps + "</td>";
      var p = r.prompt_tokens || 0, c = r.cached_tokens || 0;
      var crDenom = p + c;
      var cacheTd = crDenom > 0
        ? "<td data-label='缓存复用率'>" + F.formatPercent(c / crDenom * 100) + "</td>"
        : "<td data-label='缓存复用率' class='na'>" + F.NA + "</td>";
      html += "<tr data-date='" + r.date + "'><td>" + r.date + "</td>" +
        "<td data-label='Token 总量'>" + F.formatTokenCount(r.logical_tokens) + "</td>" +
        "<td data-label='实际计算'>" + F.formatTokenCount(r.compute_tokens) + "</td>" +
        "<td class='td-group-start' data-label='Prompt'>" + F.formatTokenCount(r.prompt_tokens) + "</td>" +
        "<td data-label='缓存复用'>" + F.formatTokenCount(r.cached_tokens) + "</td>" +
        "<td data-label='生成'>" + F.formatTokenCount(r.output_tokens) + "</td>" +
        cacheTd + covTd + gapsTd + "</tr>";
      cardHtml += _dailyDayCardHtml(date, r, today);
    });
    tbody.innerHTML = html;
    var dc = $("dailyDayCards");
    if (dc) { dc.innerHTML = cardHtml; dc.hidden = false; }
  }

  /* 时间范围模式 -> /api/daily 查询参数（custom 用 start_date/end_date） */
  function dailyQuery() {
    var base = "/api/daily";
    switch (state.dailyRangeMode) {
      case "today": return base + "?days=1";
      case "7d": return base + "?days=7";
      case "30d": return base + "?days=30";
      case "month": return base + "?month=true";
      case "custom":
        if (state.customRange) return base + "?start_date=" + state.customRange.start_date +
          "&end_date=" + state.customRange.end_date;
        return base + "?days=7";
      case "all":
      default: return base + "?all=true";
    }
  }

  /* 1.6 阶段三（任务书：时间轴完整体现所选范围）：把日行按 range 全日期展开。
  范围内无采集的日期补 _missing 占位行（趋势图不画柱、tooltip 显示「未采集数据」），
  与「用量为 0」（行存在、值为 0）区分。展开结果仅供趋势图——汇总卡/明细表/
  「N 天有数据」仍用原始行。meta 缺失、日期非法或范围 >800 天时原样返回（防图表爆炸）。 */
  function expandDailyRowsToRange(rows, meta) {
    if (!meta || !meta.start_date || !meta.end_date) return rows;
    var start = new Date(meta.start_date + "T00:00:00");
    var end = new Date(meta.end_date + "T00:00:00");
    if (isNaN(start.getTime()) || isNaN(end.getTime()) || end < start) return rows;
    var dayMs = 86400000;
    var dayCount = Math.round((end.getTime() - start.getTime()) / dayMs) + 1;
    if (dayCount > 800) return rows;
    var byDate = {};
    (rows || []).forEach(function (r) { if (r && r.date) byDate[r.date] = r; });
    var out = [];
    for (var i = 0; i < dayCount; i++) {
      var d = new Date(start.getTime() + i * dayMs);
      var iso = d.getFullYear() + "-" + ("0" + (d.getMonth() + 1)).slice(-2) +
        "-" + ("0" + d.getDate()).slice(-2);
      out.push(byDate[iso] || {
        date: iso, _missing: true,
        prompt_tokens: null, cached_tokens: null, output_tokens: null,
        logical_tokens: null, reuse_rate: null,
      });
    }
    return out;
  }

  function refreshDaily() {
    if (!_dailyReqGuard) _dailyReqGuard = charts.createReqGuard();
    var seq = _dailyReqGuard.next();
    return api.get(dailyQuery())
      .then(function (d) {
        if (!_dailyReqGuard.isCurrent(seq)) return; // §3：范围已切换，过期响应丢弃
        state.dailyData = d.days || [];
        state.dailyRangeMeta = d.range || null;
        state.dailyRowsFull = expandDailyRowsToRange(state.dailyData, state.dailyRangeMeta);
        renderUsageTrend();
        // Round 5：性能页 MTP 趋势改由 /api/mtp/range 驱动（refreshMtpRange），
        // 不再用 /api/daily 的 mtp_accept_rate 画（避免两套数据源打架 + 跨页覆盖）。
        renderDailyTable();
        renderUsageSummary();
      })
      .catch(function (e) {
        if (!_dailyReqGuard.isCurrent(seq)) return; // §3：过期失败忽略
        console.warn("daily failed:", e.message || e);
      });
  }

  /* 趋势图：日档（按天堆叠）/ 时档（今天逐小时）。
  1.6 阶段三：日档时间轴完整体现所选范围——范围内无采集的日期补 _missing 占位
  （expandDailyRowsToRange），图上不画柱、tooltip 显示「未采集数据」，与
  「用量为 0」区分；时档扩 0–23 全轴同理（charts.js 内展开）。 */
  function renderUsageTrend() {
    var hint = $("usageTrendHint");
    var useHour = state.trendGran === "hour" && state.dailyRangeMode === "today";
    if (useHour) {
      if (hint) hint.textContent = "";
      if (!state.todayHourly) {
        charts.setEmpty("chartUsageBox", true, "暂无逐小时数据", "");
      } else {
        charts.renderUsageHourlyChart("chartUsageBox", "chartUsage", state.todayHourly, state.usageChartMode);
      }
      if (!state.todayHourlyFetched) {
        state.todayHourlyFetched = true;
        refreshTodayHourly();
      }
      return;
    }
    // 非小时档（或非今天范围）：按天堆叠
    if (hint) hint.textContent = state.dailyData.length > 31 ? "可拖动缩放" : "";
    // 1.6 阶段三（任务书：时间轴完整体现所选范围）：传展开后的 dailyRowsFull
    // （范围内缺失日期补 _missing 占位行 → 图上不画柱、tooltip 显示「未采集数据」）；
    // 汇总卡/明细表仍用原始行（state.dailyData）。
    charts.renderUsageChart("chartUsageBox", "chartUsage",
      state.dailyRowsFull || state.dailyData, state.usageChartMode);
  }

  function refreshTodayHourly() {
    if (!_todayHourlyReqGuard) _todayHourlyReqGuard = charts.createReqGuard();
    var seq = _todayHourlyReqGuard.next();
    return api.get("/api/today-hourly")
      .then(function (d) {
        if (!_todayHourlyReqGuard.isCurrent(seq)) return; // §3：过期响应丢弃
        state.todayHourly = d;
        if (state.trendGran === "hour") {
          charts.renderUsageHourlyChart("chartUsageBox", "chartUsage", state.todayHourly, state.usageChartMode);
        }
      })
      .catch(function (e) {
        if (!_todayHourlyReqGuard.isCurrent(seq)) return; // §3：过期失败忽略
        console.warn("today-hourly failed:", e.message || e);
      });
  }

  function setDailyRangeMode(mode) {
    state.dailyRangeMode = mode;
    // 小时档仅"今天"可用：切到其它范围时回退日档、丢弃逐小时数据并同步分段选中态
    if (mode !== "today") {
      if (state.trendGran === "hour") {
        state.trendGran = "day";
        if (usageTrendSeg) usageTrendSeg.set("day");
      }
      state.todayHourly = null;
    }
    // 1.6 风险3：小时档禁用态跟随范围（仅「今天」范围可用）
    if (usageTrendSeg && usageTrendSeg.setDisabled) usageTrendSeg.setDisabled("hour", mode !== "today");
    state.todayHourlyFetched = false;
    refreshDaily();
    refreshUsageSummary();
  }

  /* Token 吞吐率（Round 5 §35-§58）：范围 15m/1h/6h/24h，默认 1h。
     /api/throughput 返回 samples（含 prompt/decode tps + requests + 计数/秒数）
     + window_avg（窗口加权平均吞吐，Δtoken/Δseconds）。 */
  /* 1.6.0 问题3：窗口切换竞态守卫——性能页双图/概览单图各一个代次计数器。
     懒建：避免 IIFE 顶层依赖 charts（脚本顺序 charts 先于 app，但懒建对
     挂载顺序免疫）。切窗后在途旧响应按 isCurrent 丢弃，不覆盖新选择。 */
  var _tpsReqGuard = null;
  /* §12-R2（§3）：异步竞态守卫——用量页 daily/summary、GPU live、today-hourly
     统一 createReqGuard 代次机制（与 _tpsReqGuard 同款：过期响应按 isCurrent
     丢弃）。覆盖六场景：用户切范围 / 自动轮询 / 离开再进入 / 服务切换 /
     旧请求成功或失败回调 / 多并行接口返回顺序不同。var 提升保证
     refreshUsageSummary/refreshDaily/refreshGpuLive 的引用可见。 */
  var _dailyReqGuard = null;
  var _usageSummaryReqGuard = null;
  var _gpuLiveReqGuard = null;
  var _todayHourlyReqGuard = null;

  function refreshThroughput() {
    if (!_tpsReqGuard) _tpsReqGuard = charts.createReqGuard();
    var seq = _tpsReqGuard.next();
    return api.get("/api/throughput?minutes=" + state.throughputRangeMinutes)
      .then(function (d) {
        if (!_tpsReqGuard.isCurrent(seq)) return; // 过期响应：窗口已切换，丢弃（问题3）
        state.throughputData = d;
        // 1.6 阶段五：双图（Prompt/Decode 独立 Y 轴，共享时间轴——单 Y 轴时
        // Decode 曲线被 Prompt 量级压底无法读变化）
        charts.renderDualTpsChart("chartTpsBox", "chartTps", d.samples || [], {
          pollIntervalSec: state.pollIntervalSec,
          lastActivityTs: d.last_activity_ts,
          availableMinutes: d.available_minutes,
          requestedMinutes: d.minutes,
          gaps: d.gaps,
          downsampled: !!(d.downsample && d.downsample.applied),
        });
        renderThroughputMeta(d);
        // 1.7 Iris：高级分析区「并发趋势」图——与吞吐图同源采样（同一 d.samples），
        // 折叠时 chart() 返回 null 跳过，展开后由 toggle 处理器回填渲染
        renderConcChart(d);
      })
      .catch(function (e) { console.warn("throughput failed:", e.message || e); });
  }

  /* 1.7 Iris：并发趋势图（性能页高级分析区）——与吞吐图同源采样（同一
     throughputData.samples 的 requests_processing/requests_deferred）、同窗口。
     d 省略时用缓存 state.throughputData（retheme / details 展开回填渲染）。 */
  function renderConcChart(d) {
    var src = d || state.throughputData;
    if (!src || !LM.charts) return;
    LM.charts.renderConcurrencyChart("chartConcBox", "chartConc", src.samples || [], {
      pollIntervalSec: state.pollIntervalSec,
      lastActivityTs: src.last_activity_ts,
      availableMinutes: src.available_minutes,
      requestedMinutes: src.minutes,
      gaps: src.gaps,
      downsampled: !!(src.downsample && src.downsample.applied),
    });
  }

  /* 窗口加权平均 Summary（§46-§50）：Section Header 下轻量一行，非大卡。 */
  function renderThroughputMeta(d) {
    var el = $("perfWindowAvg");
    if (!el) return;
    var avg = d.window_avg || {};
    var parts = [];
    if (avg.prompt_tps_avg != null) parts.push("Prompt " + F.formatTps(avg.prompt_tps_avg) + " tok/s");
    if (avg.decode_tps_avg != null) parts.push("Decode " + F.formatTps(avg.decode_tps_avg) + " tok/s");
    // 最近一次推理活动（§50）
    if (d.last_activity_ts != null) {
      parts.push("最近活动 " + F.formatHM(d.last_activity_ts));
    }
    if (parts.length) {
      el.innerHTML = '<span class="pwa-key">窗口平均</span><span class="pwa-sep">·</span>' +
        parts.join(' <span class="pwa-sep">·</span> ');
      el.hidden = false;
    } else {
      el.hidden = true;
    }
    // 可用数据不足所选窗口（§169：不假装 24h 完整）
    // 1.6 阶段一·修复5：CSS .partial::after 已渲染 "· 可用数据 "+attr(data-note)
    //（pages.css）——JS 只放时长，去掉重复前缀
    // 1.6.0 问题5：注记显 coverage（available_minutes）而非 window——window
    // 被 max(5,coverage) 钳制，coverage<5 时会虚报「可用数据 5 分钟」；0=空库。
    if (d.window_minutes < d.minutes) {
      el.classList.add("partial");
      var am = (d.available_minutes != null) ? d.available_minutes : d.window_minutes;
      el.dataset.note = (am >= 60
        ? (am / 60).toFixed(0) + " 小时"
        : am + " 分钟");
    } else {
      el.classList.remove("partial");
      delete el.dataset.note;
    }
    // 轻量入口：发现 stale/gap 才显示（§173）
    var link = $("perfHistoryLink");
    if (link) link.hidden = !(d.window_minutes < d.minutes || (d.samples || []).length < 3);
  }

  function refreshSummary() {
    return api.get("/api/summary")
      .then(renderSummaryCards)
      .catch(function (e) { console.warn("summary failed:", e.message || e); });
  }

  function refreshStatus() {
    state.lastStatusRefresh = Date.now();
    return api.get("/api/status")
      .then(function (d) {
        // 成功一次即清零连续失败计数
        LM.poll.streakOk("status");
        state.statusBackendOk = true;
        return applyStatus(d);
      })
      .catch(function (e) {
        // 后端不可达（区别于 llama 离线）：保留上次数据与状态，
        // 连续 >=5 次失败才把服务状态切到「不可达」（不提示单次抖动）。
        console.warn("status failed:", e.message || e);
        if (LM.poll.streakFail("status")) {
          state.statusBackendOk = false;
          ui.setStatusBadge($("ovServerState"), "offline", "不可达");
        }
      });
  }

  function refreshRuntime() {
    return api.get("/api/runtime").then(applyRuntime)
      .catch(function (e) { console.warn("runtime failed:", e.message || e); });
  }

  /* Slot 监控（Round 5 §114-§145）：一次 /api/llama/slots 拉取驱动
     顶部「活跃 Slot」+ 运行时「活跃/总 Slot」「当前序列长度」+ 下方 Slot 表/卡。
     取代此前 system.refreshLlamaSlots 单独渲染（避免两处重复请求）。 */
  /* ================= 1.3.0：Strata 后端（provider 布局 + 专属段渲染） =================
   两种后端共用同一 UI 骨架（摘要/吞吐/Slot/模型环境），Strata 专属段
   （实时推理状态 / 会话缓存与 Draft / 最近请求 / 后端硬件）只在 strata 模式显示；
   llama.cpp 专属段（MTP、运行时 llama 指标）反向隐藏。数据全部来自
   /api/strata/live（后端已白名单脱敏，前端不再二次拼接原始字段）。 */

  var STRATA_PHASE_LABELS = {
    "reading the prompt": "Prompt 处理",
    "thinking": "思考中",
    "answering": "生成回答",
    "generating": "生成中",
    "idle": null,
    "": null,
  };
  function strataPhaseLabel(phase) {
    if (phase == null) return null;
    var k = String(phase);
    if (Object.prototype.hasOwnProperty.call(STRATA_PHASE_LABELS, k)) {
      return STRATA_PHASE_LABELS[k];
    }
    return k.slice(0, 40); // 未知阶段：原值安全展示（截断防超长）
  }
  var STRATA_MODALITY_LABELS = { text: "文本", image: "图像", audio: "音频", video: "视频" };

  // 1.7 Iris：记录上一次 provider，用于检测 llama→strata 切换（回填高级分析分桶表）
  var _lastProviderForAdv = null;

  function applyProviderLayout(provider) {
    var isStrata = provider === "strata";
    var only = $("strataOnly");
    if (only) only.hidden = !isStrata;
    var mtp = $("mtpSection");
    if (mtp) mtp.hidden = isStrata;
    var llamaOnly = document.querySelectorAll(".js-llama-only");
    for (var i = 0; i < llamaOnly.length; i++) llamaOnly[i].style.display = isStrata ? "none" : "";
    // 1.6 步骤三：性能页前置的 Strata 专属段（实时推理状态 / 延迟分布）——
    // 不在 #strataOnly 容器内（主区排序需要），随 provider 切换显示/隐藏
    var strataOnlyEls = document.querySelectorAll(".js-strata-only");
    for (var j = 0; j < strataOnlyEls.length; j++) strataOnlyEls[j].style.display = isStrata ? "" : "none";
    // 「模型与运行环境」标题 + 字段标签（Strata 渲染器会再覆盖为 Strata 语义）
    var t = $("modelEnvTitle");
    if (t && t.firstChild && t.firstChild.nodeType === 3) {
      t.firstChild.nodeValue = isStrata ? "模型与引擎 " : "模型与运行环境 ";
    }
    function lbl(id, text) { var el = $(id); if (el) el.textContent = text; }
    if (isStrata) {
      lbl("llmAliasLabel", "模型"); lbl("llmFtypeLabel", "引擎版本");
      lbl("llmParamsLabel", "参数量"); lbl("llmSizeLabel", "视觉支持");
      lbl("llmBuildLabel", "Strata 构建");
    } else {
      lbl("llmAliasLabel", "模型别名"); lbl("llmFtypeLabel", "量化");
      lbl("llmParamsLabel", "参数量"); lbl("llmSizeLabel", "模型文件大小");
      lbl("llmBuildLabel", "llama.cpp 构建");
    }
    // 1.7 Iris：延迟图空态——llama.cpp 无延迟 histogram（TTFT/ITL/E2E 分位数
    // 仅 Strata 提供），清空残留图表并显示明确空态（provider 切换即时生效；
    // applyStatus 每 2s 调本函数，幂等）
    if (charts.setEmpty) {
      charts.setEmpty("chartLatTrendBox", !isStrata,
        "llama.cpp 后端无延迟 histogram",
        "TTFT / ITL / E2E 分位数由 Strata 提供（Prometheus histogram）；逐请求首 Token 延迟见「性能分析 → 请求历史」。");
    }
    // 1.7 Iris：llama→strata 切换——回填高级分析区的长上下文基线分桶表
    // （进页刷新只在已是 strata 时触发；此处覆盖停留在性能页时切换后端的场景）
    if (isStrata && _lastProviderForAdv && _lastProviderForAdv !== "strata") refreshAdvBuckets();
    _lastProviderForAdv = provider;
  }

  function refreshStrataLive() {
    return api.get("/api/strata/live")
      .then(function (d) {
        if (state.provider !== "strata") return;
        state.strataLive = d;
        renderStrataLive(d);
      })
      .catch(function (e) { console.warn("strata live failed:", e.message || e); });
  }

  function _stText(id, text) {
    var el = $(id);
    if (el) el.textContent = text == null || text === "" ? F.NA : String(text);
  }

  /* 1.3.7 S5：内存双值「31.7 GiB / 32.0 GiB」→「31.7 / 32.0 GiB」——
     单位只出现一次，缩短宽度，避免关键数值在窄列被截断（§17）。 */
  function _memPair(used, total) {
    var u = F.formatMemory(used), t = F.formatMemory(total);
    var i = u.lastIndexOf(" ");
    if (i > 0 && t.slice(-u.length + i) === u.slice(i)) {
      return u.slice(0, i) + " / " + t;
    }
    return u + " / " + t;
  }

  function renderStrataLive(d) {
    var live = d.live || {};
    var busy = !!live.busy;
    // ---- G. 实时推理状态 ----
    // 1.3.3：当前值（stPhase/stTokS/stTokSMean/stPrefill/stProgress；1.6 步骤三：处理中/等待/活跃 Slot 由顶部 KPI 唯一展示）
    // 由 1s 实时任务 renderRealtime 独占写入（§22 单一数据源，避免两套轮询互相覆盖）；
    // 1.3.6：stProgressHint（Prompt Read 进度 + 已持续时长）也归 renderRealtime
    // 独占（/api/realtime progress 字段）；这里只写本端点独有的低频/附加字段。
    _stText("stRecoveries", busy && live.reasoning_recoveries != null ? String(live.reasoning_recoveries) : null);
    // 引擎运行时长 + 并发（/v1/status 5 分钟低频；null=尚未取到）
    var up = d.uptime || {};
    _stText("stUptime", up.uptime_s != null ? F.formatDuration(Math.round(up.uptime_s)) : null);
    if (up.concurrency_serving != null || up.concurrency_requested != null) {
      var conc = $("stConcurrency");
      if (conc) {
        conc.textContent = (up.concurrency_serving != null ? up.concurrency_serving : "--")
          + " / " + (up.concurrency_requested != null ? up.concurrency_requested : "--");
        conc.classList.remove("dim");
      }
    } else {
      _stText("stConcurrency", null);
    }

    // ---- H. 会话缓存与 Draft（1.3.2：完整块 + Draft 加权口径） ----
    var cc = d.conversation_cache;
    _stText("stCCEnabled", cc ? (cc.enabled ? "已启用" : "未启用") : null);
    _stText("stCCBudget", cc && cc.budget_mib != null ? F.formatInt(cc.budget_mib) + " MiB" : null);
    if (cc && (cc.slots != null || cc.parked != null)) {
      var cs = $("stCCSlots");
      if (cs) {
        cs.textContent = (cc.slots != null ? F.formatInt(cc.slots) : "--")
          + " / parked " + (cc.parked != null ? F.formatInt(cc.parked) : "--");
        cs.classList.remove("dim");
      }
    } else {
      _stText("stCCSlots", null);
    }
    _stText("stCCBytes", cc && cc.bytes != null ? F.formatMemory(cc.bytes) : null);
    if (cc && (cc.parks != null || cc.restores != null)) {
      var pr = $("stCCParkRestore");
      if (pr) {
        pr.textContent = (cc.parks != null ? F.formatInt(cc.parks) : "--")
          + " / " + (cc.restores != null ? F.formatInt(cc.restores) : "--");
        pr.classList.remove("dim");
      }
    } else {
      _stText("stCCParkRestore", null);
    }
    _stText("stCCEvictions", cc && cc.evictions != null ? F.formatInt(cc.evictions) : null);
    // 最后事件（park/restore/eviction + 相对时间）
    if (cc && cc.last_event) {
      _stText("stCCLastEvent", cc.last_event);
      var leTime = $("stCCLastEventTime");
      if (leTime) {
        leTime.textContent = cc.last_at != null
          ? "· " + F.formatAgo(Math.max(0, Math.round(Date.now() / 1000 - cc.last_at)))
          : "";
      }
    } else {
      _stText("stCCLastEvent", null);
      var leTime2 = $("stCCLastEventTime");
      if (leTime2) leTime2.textContent = "";
    }
    _stText("stCCReused", cc && cc.reused_tokens != null ? F.formatTokenCount(cc.reused_tokens) : null);
    _stText("stCCRequests", cc && cc.requests != null
      ? F.formatInt(cc.requests) + (cc.requests_reused != null ? " / " + F.formatInt(cc.requests_reused) + " 复用" : "") : null);
    // Draft 接受率：加权口径（Σ accepted / Σ offered，后端聚合；
    // 不是各请求接受率的算术平均——A(1/1)+B(1000/500) = 501/1001 ≈ 50%，不是 75%）
    var agg = d.draft_aggregate;
    var draftHint = $("stDraftHint");
    if (agg && agg.offered > 0 && agg.rate != null) {
      _stText("stDraftRate", F.formatPercent(agg.rate * 100, 1));
      if (draftHint) draftHint.textContent = F.formatInt(agg.accepted) + " / " + F.formatInt(agg.offered) + "（加权）";
    } else {
      _stText("stDraftRate", null);
      if (draftHint) draftHint.textContent = "";
    }

    // ---- I. 最近请求（DOM 构建，data-label 供移动端卡片化；
    //      1.3.2：用户"查看更多"后以全量列表为准，轮询不覆写） ----
    var reqs = state.strataReqsExpanded || (d.recent_requests || []);
    var box = $("stReqList");
    if (box) {
      box.innerHTML = "";
      if (!reqs.length) {
        var empty = document.createElement("div");
        empty.className = "stat-hint";
        empty.textContent = "暂无请求记录";
        box.appendChild(empty);
      } else {
        box.appendChild(_strataReqTable(reqs));
      }
    }
    var moreBtn = $("stReqMoreBtn");
    if (moreBtn) {
      // 缓存请求数 > 0 才显示；展开后显示"收起"
      moreBtn.hidden = !(d.recent_requests || []).length && !state.strataReqsExpanded;
      moreBtn.textContent = state.strataReqsExpanded ? "收起" : "查看更多";
    }

    // ---- J. 后端硬件（Strata 主机） ----
    var hw = d.hardware || {};
    var hwLive = hw.live || {}, hwStatic = hw["static"] || {};
    _stText("stHwGpuName", hwStatic.gpu_name || null);
    _stText("stHwGpuUtil", hwLive.gpu_util != null ? F.formatPercent(hwLive.gpu_util, 0) : null);
    _stText("stHwGpuMem", hwLive.gpu_mem_used != null && hwLive.gpu_mem_total
      ? _memPair(hwLive.gpu_mem_used, hwLive.gpu_mem_total) : null);
    _stText("stHwGpuTemp", (hwLive.gpu_temp != null ? Math.round(hwLive.gpu_temp) + " °C" : "") +
      (hwLive.gpu_power != null ? " · " + Math.round(hwLive.gpu_power) + " W" : "") || null);
    _stText("stHwCpuName", hwStatic.cpu_name || null);
    // 1.3.7 P3：截断时悬停可见全名
    var _cpuEl = $("stHwCpuName");
    if (_cpuEl) _cpuEl.title = hwStatic.cpu_name || "";
    _stText("stHwRam", hwLive.ram_used != null && hwLive.ram_total
      ? _memPair(hwLive.ram_used, hwLive.ram_total) : null);
    // PCIe 实时 RX/TX（MB/s）+ 链路代际/宽度（实际/最大）
    // 1.3.7 P3：>=1000 MB/s 加千分位（1,234.5 而非 1234.5）
    var _pcieFmt = function (v) { return (v >= 1000 ? F.formatInt(v) : F.formatTps(v)) + " MB/s"; };
    _stText("stHwPcieRx", hwLive.gpu_pcie_rx_mb != null ? _pcieFmt(hwLive.gpu_pcie_rx_mb) : null);
    _stText("stHwPcieTx", hwLive.gpu_pcie_tx_mb != null ? _pcieFmt(hwLive.gpu_pcie_tx_mb) : null);
    if (hwLive.gpu_pcie_gen != null || hwLive.gpu_pcie_width != null) {
      var linkParts = [];
      if (hwLive.gpu_pcie_gen != null) linkParts.push("Gen" + hwLive.gpu_pcie_gen);
      if (hwLive.gpu_pcie_width != null) linkParts.push("x" + hwLive.gpu_pcie_width);
      var linkStr = linkParts.join(" ");
      if (hwLive.gpu_pcie_gen_max != null && hwLive.gpu_pcie_width_max != null
          && (hwLive.gpu_pcie_gen_max !== hwLive.gpu_pcie_gen
              || hwLive.gpu_pcie_width_max !== hwLive.gpu_pcie_width)) {
        linkStr += "（最大 Gen" + hwLive.gpu_pcie_gen_max + " x" + hwLive.gpu_pcie_width_max + "）";
      }
      _stText("stHwPcieLink", linkStr || null);
    } else {
      _stText("stHwPcieLink", null);
    }
    var hwSub = $("stHwSub");
    if (hwSub) hwSub.textContent = d.server_local ? "本机（" + (d.server_id || "") + "）" : "Strata 主机（" + (d.server_id || "") + "）";

    // ---- K. 引擎与资源详情（/metrics engine 白名单） ----
    var eng2 = d.engine || {};
    if (eng2.expert_slots != null || eng2.expert_slots_primary != null) {
      var ex = $("stEngExpert");
      if (ex) {
        ex.textContent = F.formatInt(eng2.expert_slots != null ? eng2.expert_slots : null);
        if (eng2.expert_slots_primary != null) {
          ex.textContent += "（主 " + F.formatInt(eng2.expert_slots_primary) + "）";
        }
        ex.classList.remove("dim");
      }
    } else {
      _stText("stEngExpert", null);
    }
    // KV：kv_resident（驻留槽位）+ kv（量化类型如 "int8"，或数字上限）
    if (eng2.kv_resident != null || eng2.kv != null) {
      var kvParts = [];
      if (eng2.kv_resident != null) kvParts.push(F.formatInt(eng2.kv_resident));
      if (eng2.kv != null) {
        if (typeof eng2.kv === "number" && isFinite(eng2.kv)) {
          kvParts.push("/ " + F.formatInt(eng2.kv));
        } else {
          kvParts.push("（" + eng2.kv + "）");
        }
      }
      _stText("stEngKv", kvParts.join(" ") || null);
    } else {
      _stText("stEngKv", null);
    }
    _stText("stEngBatch", (eng2.batch_slots != null || eng2.batch_groups != null)
      ? (eng2.batch_slots != null ? F.formatInt(eng2.batch_slots) : "--")
          + " / " + (eng2.batch_groups != null ? F.formatInt(eng2.batch_groups) : "--") : null);
    // §12-R2（§5）：推测解码——机制来源以引擎明确上报的 drafting 字段为准
    //（"mtp"→MTP、"dflash2"→DFlash2、其他明确值原样）；drafting 缺失时机制
    // 显示"未知"——不得按 spec/mtp_max/lookup 参数猜测机制（旧版见 mtp_max
    // 即标 MTP）。深度（mtp_max/lookup）为补充事实；悬停优先 drafting_note。
    var draftType = eng2.drafting != null && eng2.drafting !== "" ? String(eng2.drafting).toLowerCase() : null;
    var specMech = draftType === "mtp" ? "MTP"
      : (draftType === "dflash2" || draftType === "dflash") ? "DFlash2"
      : draftType ? String(eng2.drafting) : "未知";
    if (eng2.spec != null || eng2.mtp_max != null || eng2.lookup != null || eng2.drafting != null) {
      var specParts = [specMech];
      // §1.6.1 ⑤：mtp_max 是 MTP 专属深度——仅机制为 MTP 时展示；DFlash2/其他/
      // 未知机制不得把 mtp_max 当作其预测深度（任务：mtp_max 不作 DFlash2 深度）
      if (specMech === "MTP" && eng2.mtp_max != null) specParts.push("×" + eng2.mtp_max);
      if (eng2.lookup != null) specParts.push("lookup ×" + eng2.lookup);
      var specText = specParts.join(" · ");
      _stText("stEngSpec", specText);
      // 1.3.7 P3：截断时悬停可见全文；§12-R2（§5）：drafting_note 优先（说明机制边界）
      var _specEl = $("stEngSpec");
      if (_specEl) _specEl.title = eng2.drafting_note ? (specMech + "：" + eng2.drafting_note) : specText;
    } else {
      _stText("stEngSpec", null);
    }
    _stText("stEngPool", eng2.pool_workers != null ? F.formatInt(eng2.pool_workers) : null);
    _stText("stEngVramFree", eng2.vram_free_mib != null ? F.formatInt(eng2.vram_free_mib) + " MiB" : null);
    _stText("stEngArena", eng2.arena_mib != null ? F.formatInt(eng2.arena_mib) + " MiB" : null);
    // pcie_frac 可能是字符串（如 "0.20"）
    var pcieFrac = parseFloat(eng2.pcie_frac);
    _stText("stEngPcieFrac", isFinite(pcieFrac) ? F.formatPercent(pcieFrac * 100, 0) : null);

    // ---- Slot 监控（E 段，与 llama.cpp 共用容器） ----
    renderStrataSlots(d);

    // ---- 运行时摘要兜底 + 模型环境（F 段） ----
    // 1.6.0 问题6：perfActiveSlots 钉住 Slot 语义——/slots is_processing 计数 /
    // 总 Slot 数（与 llama.cpp activeSlotStats 同口径）。活跃请求/排队由
    // perfProcessing/perfQueued（Telemetry work.active/queued，含 Slot 外请求）、
    // 并发配置由 stConcurrency 承载。slots 空显式 --：旧 guard 在 slots 空时
    // 整块跳过 → 保留上一轮旧值（bug）。
    var ps = $("perfActiveSlots");
    if (ps) ps.textContent = _strataActiveSlots(d) || F.NA;
    var model = d.model;
    if (model) {
      var ctxEl = $("rtContextMax");
      if (ctxEl && ctxEl.textContent === F.NA && model.context_window != null) {
        ctxEl.textContent = F.formatTokenCount(model.context_window);
      }
      _stText("llmContext", model.context_window != null ? F.formatTokenCount(model.context_window) : null);
      _stText("llmSlots", model.total_slots != null ? String(model.total_slots) : null);
      _stText("llmAlias", model.model || model.model_file_name || null);
      var modal = [];
      var im = model.input_modalities;
      if (Object.prototype.toString.call(im) === "[object Array]") {
        for (var mi = 0; mi < im.length; mi++) {
          modal.push(STRATA_MODALITY_LABELS[im[mi]] || im[mi]);
        }
      }
      _stText("llmModal", modal.length ? modal.join(" · ") : null);
      var eng = d.engine || {};
      _stText("llmFtype", eng.version || null);
      _stText("llmSize", model.vision_supported == null ? null : (model.vision_supported ? "支持" : "不支持"));
      _stText("llmBuild", model.build_info || eng.version || null);
      var buildEl = $("llmBuild");
      if (buildEl) buildEl.title = model.build_info || "";
    }
  }

  /* Strata 请求表（DOM 构建；列：时间 / 结束 / Prompt / 缓存复用率 / 生成 /
     生成速度 / Prefill 速度 / Draft / Expert 命中率 / PCIe 份额；
     1.3.2：Expert 字段为每请求原始值（不做跨请求加权平均） */
  function _strataReqTable(reqs) {
    var nowSec = Date.now() / 1000;
    function relTime(t) {
      if (t == null) return "--";
      var age = nowSec - Number(t);
      if (age < 0) age = 0;
      return F.formatAgo(Math.round(age));
    }
    var wrap = document.createElement("div");
    wrap.className = "slot-table-wrap";
    var head = document.createElement("thead");
    head.innerHTML = "<tr>" +
      "<th>时间</th><th>结束</th><th class=\"num\">Prompt</th><th class=\"num\">缓存复用率</th>" +
      "<th class=\"num\">生成</th><th class=\"num\">生成速度</th><th class=\"num\">Prefill 速度</th>" +
      "<th class=\"num\">Draft 接受率</th><th class=\"num\">Expert 命中</th><th class=\"num\">PCIe 份额</th>" +
      "</tr>";
    var body = document.createElement("tbody");
    for (var i = 0; i < reqs.length; i++) {
      var r = reqs[i];
      var tr = document.createElement("tr");
      tr.className = "slot-row";
      function cell(label, val, cls) {
        var td = document.createElement("td");
        td.className = (val == null ? "na " : "") + (cls || "num");
        td.setAttribute("data-label", label);
        td.textContent = val == null ? F.NA : val;
        return td;
      }
      tr.appendChild(cell("时间", relTime(r.time), ""));
      tr.appendChild(cell("结束", r.finish_label || null, ""));
      tr.appendChild(cell("Prompt", r.prompt_total != null ? F.formatTokenCount(r.prompt_total) : null));
      tr.appendChild(cell("缓存复用率", r.prompt_reuse_rate != null ? F.formatPercent(r.prompt_reuse_rate * 100, 1) : null));
      tr.appendChild(cell("生成", r.output_tokens != null ? F.formatTokenCount(r.output_tokens) : null));
      tr.appendChild(cell("生成速度", r.decode_tok_s != null ? F.formatTps(r.decode_tok_s) + " tok/s" : null));
      tr.appendChild(cell("Prefill 速度", r.prefill_tok_s != null ? F.formatTps(r.prefill_tok_s) + " tok/s" : null));
      tr.appendChild(cell("Draft 接受率", r.draft_accept_rate != null ? F.formatPercent(r.draft_accept_rate * 100, 1) : null));
      // Expert VRAM 命中率 / PCIe 份额：每请求原始值（0-1）
      tr.appendChild(cell("Expert 命中", r.expert_hit_rate != null ? F.formatPercent(r.expert_hit_rate * 100, 1) : null));
      tr.appendChild(cell("PCIe 份额", r.expert_pcie_share != null ? F.formatPercent(r.expert_pcie_share * 100, 1) : null));
      body.appendChild(tr);
    }
    var table = document.createElement("table");
    table.className = "slot-table";
    table.appendChild(head);
    table.appendChild(body);
    wrap.appendChild(table);
    return wrap;
  }

  /* Strata Slot 表（与 llama.cpp 共用 #llmSlotList 容器；列：Slot / 状态 / 上下文） */
  function renderStrataSlots(d) {
    var box = $("llmSlotList");
    if (!box) return;
    var slots = d.slots || [];
    box.innerHTML = "";
    if (!slots.length) {
      var empty = document.createElement("div");
      empty.className = "stat-hint";
      empty.textContent = "暂无 Slot 数据";
      box.appendChild(empty);
      return;
    }
    var wrap = document.createElement("div");
    wrap.className = "slot-table-wrap";
    var head = document.createElement("thead");
    head.innerHTML = "<tr><th>Slot</th><th>状态</th><th class=\"num\">保留上下文</th><th class=\"num\">窗口上限</th></tr>";
    var body = document.createElement("tbody");
    for (var i = 0; i < slots.length; i++) {
      var s = slots[i];
      var active = !!s.is_processing;
      var tr = document.createElement("tr");
      tr.className = "slot-row" + (active ? " active" : " idle");
      function cell(label, val, cls) {
        var td = document.createElement("td");
        td.className = (cls || "") + (val == null || val === "" ? " na" : " num");
        td.setAttribute("data-label", label);
        td.innerHTML = val == null || val === "" ? F.NA : val;
        return td;
      }
      tr.appendChild(cell("Slot", "Slot " + (s.id == null ? "?" : s.id)));
      tr.appendChild(cell("状态", '<span class="slot-state' + (active ? " busy" : "") + '">' + (active ? "处理中" : "空闲") + "</span>", ""));
      var ctxHtml;
      // §12-R2 ⑤⑥：与概览/_slotContextCell 同一口径——formatCtxPct（floor，
      // 99.99% 而非舍入的 100.0%）+ 85/95 阈值 + n_ctx<=0 禁 0/0 与除零
      if (s.n_prompt_tokens != null && s.n_ctx != null && s.n_ctx > 0) {
        var pct = F.ctxPercent(s.n_prompt_tokens, s.n_ctx);
        var lvl = F.ctxLevel(pct);
        var cls = lvl === "crit" ? " crit" : (lvl === "warn" ? " warn" : "");
        ctxHtml = F.formatTokenCount(s.n_prompt_tokens) + ' / ' + F.formatTokenCount(s.n_ctx) +
          '<span class="slot-ctx-pct"> · ' + F.formatCtxPct(s.n_prompt_tokens, s.n_ctx) + "</span>";
      } else if (s.n_prompt_tokens != null) {
        ctxHtml = F.formatTokenCount(s.n_prompt_tokens);
      } else {
        ctxHtml = null;
      }
      tr.appendChild(cell("保留上下文", ctxHtml, "slot-ctx"));
      tr.appendChild(cell("窗口上限", s.n_ctx != null ? F.formatTokenCount(s.n_ctx) : null));
      body.appendChild(tr);
    }
    var table = document.createElement("table");
    table.className = "slot-table";
    table.appendChild(head);
    table.appendChild(body);
    wrap.appendChild(table);
    box.appendChild(wrap);
  }

  /* ================= 1.3.2：Strata 延迟分布 / PCIe 趋势 / 查看更多请求 ================= */

  var strataLatencyMinutes = 60;
  var strataHwTrendMinutes = 60;
  var strataReqsLoading = false;

  function _fmtLatencyMs(sec) {
    if (sec == null) return F.NA;
    var ms = sec * 1000;
    if (ms < 1) return ms.toFixed(2) + " ms";
    if (ms < 1000) return ms.toFixed(0) + " ms";
    // >=1s：秒 + 1~2 位小数（formatDuration 会取整成"2秒"丢精度）
    if (sec < 60) return sec.toFixed(2).replace(/\.?0+$/, "") + " s";
    return F.formatDuration(sec, 1);
  }

  function refreshStrataLatency() {
    if (state.provider !== "strata") return Promise.resolve();
    return api.get("/api/strata/latency?minutes=" + strataLatencyMinutes + "&series=true")
      .then(function (d) {
        if (state.provider !== "strata") return;
        var m = d.metrics || {};
        function put(prefix, key) {
          var v = m[key];
          var p50 = v && v.p50 != null ? _fmtLatencyMs(v.p50) : null;
          var p95 = v && v.p95 != null ? "P95 " + _fmtLatencyMs(v.p95) : null;
          var cnt = v ? v.count : 0;
          _stText(prefix + "P50", p50);
          var h = $(prefix + "P95");
          if (h) {
            h.textContent = p95 != null ? p95 + (cnt ? " · " + F.formatInt(cnt) + " 样本" : " · 无样本") : "";
            h.style.display = h.textContent ? "" : "none";
          }
        }
        put("stLatTtft", "ttft");
        put("stLatItl", "itl");
        put("stLatE2e", "e2e");
        // 总样本提示（三指标窗口样本数）
        var hint = $("stLatSampleHint");
        if (hint) {
          var parts = [];
          if (m.ttft && m.ttft.count) parts.push("TTFT " + F.formatInt(m.ttft.count));
          if (m.itl && m.itl.count) parts.push("ITL " + F.formatInt(m.itl.count));
          if (m.e2e && m.e2e.count) parts.push("E2E " + F.formatInt(m.e2e.count));
          hint.textContent = parts.length
            ? "窗口样本：" + parts.join(" / ") + (d.itl_is_estimate ? "（ITL 为每请求平均间隙估计）" : "")
            : "窗口内暂无延迟样本（-- 表示无数据，不是 0ms）";
        }
        // 1.5.0 B3：延迟趋势时序缓存 + 图表渲染（与分位数统计同卡片，chartLatTrendBox）
        state.strataLatency = d.series || null;
        if (LM.charts) LM.charts.renderLatencyTrendChart("chartLatTrendBox", "chartLatTrend", state.strataLatency);
      })
      .catch(function (e) { console.warn("strata latency failed:", e.message || e); });
  }

  /* 1.7 Iris：长上下文基线——上下文长度分桶表（性能页高级分析区，仅 Strata）。
     数据源 /api/perf/stats（服务端全量聚合 stats.context_buckets，按 prompt 长度分桶，
     与上方双图的分钟级窗口无关）；空桶由服务端省略；拉取失败/无数据 → "—"，不外推。 */
  function refreshAdvBuckets() {
    var tbody = $("perfAdvBuckets");
    var hint = $("perfAdvBucketsHint");
    if (!tbody) return Promise.resolve();
    function num(v, digits) {
      return v == null || isNaN(v) ? F.NA : Number(v).toFixed(digits);
    }
    function rate(v) {
      return v == null || isNaN(v) ? F.NA : F.formatRatio(v);
    }
    return api.get("/api/perf/stats").then(function (data) {
      var st = (data && data.stats) || null;
      var buckets = (st && st.context_buckets) || [];
      if (!buckets.length) {
        tbody.innerHTML = '<tr><td colspan="8">' + F.NA + " 无数据（窗口内无带 prompt 长度的请求）</td></tr>";
        if (hint) hint.textContent = "按 Prompt 长度分桶（服务端全量聚合，与上方双图的分钟级窗口无关）；空桶不显示；— 表示无数据，不外推。";
        return;
      }
      tbody.innerHTML = buckets.map(function (b) {
        /* data-label：移动端 mobile-card-table 行卡片的列标签（mobile.css attr(data-label)） */
        return "<tr><td>" + (b.label != null ? String(b.label) : F.NA) + "</td>" +
          "<td data-label=\"样本\">" + (b.n != null ? F.formatInt(b.n) : F.NA) + "</td>" +
          "<td data-label=\"Decode 均值\">" + num(b.decode_mean, 1) + "</td>" +
          "<td data-label=\"中位\">" + num(b.decode_median, 1) + "</td>" +
          "<td data-label=\"P95\">" + num(b.decode_p95, 1) + "</td>" +
          "<td data-label=\"首 Token 均值\">" + num(b.ttft_mean, 2) + " s</td>" +
          "<td data-label=\"接受率\">" + rate(b.accept_rate) + "</td>" +
          "<td data-label=\"缓存读取率\">" + rate(b.cache_reuse_rate) + "</td></tr>";
      }).join("");
      if (hint) hint.textContent = "按 Prompt 长度分桶（服务端全量聚合，与上方双图的分钟级窗口无关）；空桶不显示；— 表示无数据，不外推。";
    }).catch(function (e) {
      tbody.innerHTML = '<tr><td colspan="8">' + F.NA + " 加载失败（" + (e && e.message ? e.message : e) + "）</td></tr>";
      if (hint) hint.textContent = "按 Prompt 长度分桶（服务端全量聚合）；— 表示无数据。";
      console.warn("perf stats buckets failed:", e && e.message ? e.message : e);
    });
  }

  function refreshStrataHwTrend() {
    if (state.provider !== "strata") return Promise.resolve();
    return api.get("/api/strata/hardware-trend?minutes=" + strataHwTrendMinutes)
      .then(function (d) {
        if (state.provider !== "strata") return;
        if (LM.charts) LM.charts.renderPcieTrendChart("chartPcie", d.series || []);
      })
      .catch(function (e) { console.warn("strata hw trend failed:", e.message || e); });
  }

  /* 最近请求"查看更多"（?requests=all，后端 30s TTL 缓存 + 上限 200） */
  function toggleStrataReqsMore() {
    var btn = $("stReqMoreBtn");
    if (btn && btn.textContent === "收起") {
      state.strataReqsExpanded = null;
      renderStrataLive(state.strataLive || {});
      return;
    }
    if (strataReqsLoading) return;
    strataReqsLoading = true;
    if (btn) btn.disabled = true;
    api.get("/api/strata/requests?limit=200")
      .then(function (d) {
        strataReqsLoading = false;
        var reqs = (d && d.requests) || [];
        if (reqs.length) {
          state.strataReqsExpanded = reqs;
        }
        renderStrataLive(state.strataLive || {});
      })
      .catch(function (e) {
        strataReqsLoading = false;
        console.warn("strata requests all failed:", e.message || e);
        if (btn) { btn.disabled = false; }
      });
  }

  /* ================= 1.3.2：llama.cpp Router 实例 / LoRA ================= */

  function _routerEventDetail(ev) {
    var bits = [];
    if (ev.model) bits.push(ev.model);
    if (ev.status) bits.push(ev.status);
    if (ev.stage_value != null) {
      // progress 是阶段内 0~1（不是整模型百分比）
      bits.push("阶段 " + (ev.stage_index != null ? ev.stage_index : "?") + " " +
        Math.round(ev.stage_value * 100) + "%");
    }
    return bits.join(" · ");
  }

  function refreshLlamaRouter() {
    if (state.provider !== "llamacpp") return Promise.resolve();
    return api.get("/api/llama/router")
      .then(function (d) {
        if (state.provider !== "llamacpp") return;
        var sub = $("routerSub");
        var sel = $("routerSelected");
        var sse = $("routerSseState");
        var list = $("routerModelList");
        var feed = $("routerEventFeed");
        if (!d || !d.is_router) {
          // 非 Router 模式：段内容收起（保留段标题 + "未检测到"）
          if (sub) sub.textContent = "未检测到 Router 模式";
          if (sel) { sel.textContent = "--"; sel.classList.add("dim"); }
          if (sse) { sse.textContent = "--"; sse.classList.add("dim"); }
          if (list) list.innerHTML = "";
          if (feed) { feed.hidden = true; feed.innerHTML = ""; }
          return;
        }
        if (sub) sub.textContent = d.models.length + " 个实例";
        if (sel) { sel.textContent = d.selected || "（选择中）"; sel.classList.remove("dim"); }
        if (sse) {
          sse.textContent = d.sse_connected ? "已连接" : "重连中";
          sse.classList.remove("dim");
        }
        // 实例列表（basename + 状态 + 阶段进度）
        if (list) {
          list.innerHTML = "";
          var wrap = document.createElement("div");
          wrap.className = "slot-table-wrap router-models";
          var head = document.createElement("thead");
          head.innerHTML = "<tr><th>实例</th><th>状态</th><th class=\"num\">进度</th></tr>";
          var body = document.createElement("tbody");
          for (var i = 0; i < d.models.length; i++) {
            var m = d.models[i];
            var tr = document.createElement("tr");
            tr.className = "slot-row" + (m.id === d.selected ? " active" : "");
            var nameTd = document.createElement("td");
            nameTd.setAttribute("data-label", "实例");
            nameTd.textContent = (m.name || m.id || "--") +
              (m.path_name ? "（" + m.path_name + "）" : "") +
              (m.id === d.selected ? " · 监控中" : "");
            tr.appendChild(nameTd);
            var stTd = document.createElement("td");
            stTd.setAttribute("data-label", "状态");
            var stCls = m.status === "loaded" ? "loaded" :
              (m.status === "unloaded" ? "unloaded" : "other");
            var stLabel = m.status === "loaded" ? "已加载" :
              (m.status === "unloaded" ? "未加载" : (m.status || "--"));
            stTd.innerHTML = '<span class="slot-state model-status ' + stCls + '">' + stLabel + "</span>";
            tr.appendChild(stTd);
            var pgTd = document.createElement("td");
            pgTd.className = "num";
            pgTd.setAttribute("data-label", "进度");
            if (m.progress_stage_value != null) {
              pgTd.textContent = "阶段 " + (m.progress_stage_index != null ? m.progress_stage_index : "?") +
                " " + Math.round(m.progress_stage_value * 100) + "%";
            } else {
              pgTd.textContent = F.NA;
              pgTd.classList.add("na");
            }
            tr.appendChild(pgTd);
            body.appendChild(tr);
          }
          var table = document.createElement("table");
          table.className = "slot-table";
          table.appendChild(head);
          table.appendChild(body);
          wrap.appendChild(table);
          list.appendChild(wrap);
        }
        // SSE 事件流（尾部最多 30 条；新 -> 旧）
        if (feed) {
          var evs = (d.sse_events || []).slice(-30).reverse();
          if (!evs.length) {
            feed.hidden = true;
            feed.innerHTML = "";
          } else {
            feed.hidden = false;
            feed.innerHTML = '<div class="re-title"><span>加载 / 状态事件（去重，最多 100 条）</span></div>';
            var nowMs = Date.now();
            for (var ei = 0; ei < evs.length; ei++) {
              var ev = evs[ei];
              var row = document.createElement("div");
              row.className = "re-item";
              var tSpan = document.createElement("span");
              tSpan.className = "re-time";
              tSpan.textContent = F.formatAgo(Math.max(0, Math.round((nowMs / 1000) - ev.t)));
              var eSpan = document.createElement("span");
              eSpan.className = "re-event";
              eSpan.textContent = ev.event || "message";
              var dSpan = document.createElement("span");
              dSpan.className = "re-detail";
              var detail = _routerEventDetail(ev);
              dSpan.textContent = detail || "—";
              dSpan.title = detail || "";
              row.appendChild(tSpan);
              row.appendChild(eSpan);
              row.appendChild(dSpan);
              feed.appendChild(row);
            }
          }
        }
      })
      .catch(function (e) { console.warn("llama router failed:", e.message || e); });
  }

  function refreshLlamaLora() {
    if (state.provider !== "llamacpp") return Promise.resolve();
    return api.get("/api/llama/lora")
      .then(function (d) {
        if (state.provider !== "llamacpp") return;
        var box = $("loraList");
        if (!box) return;
        box.innerHTML = "";
        var adapters = (d && d.adapters) || [];
        if (!adapters.length) {
          var empty = document.createElement("div");
          empty.className = "stat-hint";
          empty.textContent = d && d.available ? "未加载 LoRA" : "暂无 LoRA 数据";
          box.appendChild(empty);
          return;
        }
        var list = document.createElement("div");
        list.className = "lora-list";
        for (var i = 0; i < adapters.length; i++) {
          var a = adapters[i];
          var row = document.createElement("div");
          row.className = "lora-item";
          var name = document.createElement("span");
          name.className = "lora-name";
          name.textContent = a.name || a.id || "--";
          name.title = a.name || a.id || "";
          var scale = document.createElement("span");
          scale.className = "lora-scale";
          scale.textContent = a.scale != null ? "scale " + a.scale : "";
          row.appendChild(name);
          row.appendChild(scale);
          list.appendChild(row);
        }
        box.appendChild(list);
      })
      .catch(function (e) { console.warn("llama lora failed:", e.message || e); });
  }

  function refreshSlots() {
    if (state.provider === "strata") return refreshStrataLive();
    return api.get("/api/llama/slots")
      .then(function (d) {
        state.slotsData = d;
        renderActiveSlots();
        renderCurrentSequence();
        // 上下文窗口上限兜底：/api/runtime 的 context_max 为 null 时，
        // 用 slot 的 n_ctx（llama-server 配置的窗口上限）填充。
        var slots = d && d.slots;
        var ctx = slots && slots.length && slots[0].n_ctx != null ? slots[0].n_ctx : null;
        var rtCtx = $("rtContextMax");
        if (rtCtx && ctx != null && rtCtx.textContent === F.NA) {
          rtCtx.textContent = F.formatTokenCount(ctx);
        }
        if (LM.system) LM.system.renderSlotsOnly(d);
      })
      .catch(function (e) { console.warn("slots failed:", e.message || e); });
  }

  function refreshDataQuality() {
    // UI-010：并行（原串行两跳）
    return Promise.allSettled([api.get("/api/data/quality"), api.get("/api/health")])
      .then(function (rs) {
        if (rs[0].status === "fulfilled") state.quality = rs[0].value;
        if (rs[1].status === "fulfilled") state.health = rs[1].value;
        renderDataQuality();
      });
  }

  function refreshGpuStatus() {
    return api.get("/api/gpu/status")
      .then(function (d) {
        if (d && d.available) {
          LM.poll.streakOk("gpu");
          applyGpuStatus(d);
        } else if (LM.poll.streakFail("gpu")) {
          // 后端连续 >=5 次报告不可用才切「不可用」；之前保留上次成功数据与状态
          applyGpuStatus(d);
        }
      })
      .catch(function (e) {
        // 1.2.1：连续 >=5 次采集失败才提示；之前保留最后成功的数据
        console.warn("gpu status failed:", e.message || e);
        if (LM.poll.streakFail("gpu")) {
          var stateEl = $("gpuPageState");
          if (stateEl) ui.setStatusBadge(stateEl, "offline", "不可用");
          var reasonEl = $("gpuUnavailReason");
          if (reasonEl) { reasonEl.textContent = "GPU 采集失败"; reasonEl.style.display = ""; }
        }
      });
  }

  function refreshGpuLive() {
    if (!_gpuLiveReqGuard) _gpuLiveReqGuard = charts.createReqGuard();
    var seq = _gpuLiveReqGuard.next();
    // Round-4：24h 范围点量大，后端降采样到 ~1000 点/series 控制传输与渲染；
    // 短范围用默认 2000。
    var mp = state.gpuRangeMinutes >= 1440 ? 1000 : 2000;
    return api.get("/api/gpu/live?minutes=" + state.gpuRangeMinutes + "&max_points=" + mp)
      .then(function (d) {
        if (!_gpuLiveReqGuard.isCurrent(seq)) return; // §3：范围已切换，过期响应丢弃
        applyGpuLive(d);
      })
      .catch(function (e) {
        if (!_gpuLiveReqGuard.isCurrent(seq)) return; // §3：过期失败忽略
        console.warn("gpu live failed:", e.message || e);
      });
  }

  function refreshGpuDaily() {
    // 1.5.0 B8：days=1 -> 30——renderGpuEnergy 仍按今日行取数（date 过滤），
    // 同一响应多渲染一张近 30 日多日能耗趋势图（按日跨卡求和）。
    return api.get("/api/gpu/daily?days=30").then(function (d) {
      renderGpuEnergy(d);
      renderGpuEnergyTrend(d);
      return d;
    })
      .catch(function (e) { console.warn("gpu daily failed:", e.message || e); });
  }

  function refreshMtp() {
    return api.get("/api/mtp").then(applyMtp)
      .catch(function (e) { console.warn("mtp failed:", e.message || e); });
  }

  /* ================= 启动 ================= */

  /* ================= 自定义时间范围（日历图标按钮 + 弹层） =================
  起止为服务器本机日历日（'YYYY-MM-DD'）：start ≤ end ≤ today。
  应用后进入 custom 模式（dailyQuery/usageSummaryQuery 用 start_date/end_date）。 */
  function _serverTodayDate() {
    var meta = state.dailyRangeMeta;
    if (meta && meta.today) return meta.today;
    // 兜底：本地日期（meta 尚未到达）——仅作弹层 max 的初值
    var d = new Date();
    return d.getFullYear() + "-" + _pad2(d.getMonth() + 1) + "-" + _pad2(d.getDate());
  }
  function initCustomRange() {
    var btn = $("usageRangeCustom");
    if (!btn || btn.dataset.wired) return;
    btn.dataset.wired = "1";
    var iconEl = $("usageRangeCustomIcon");
    if (iconEl && LM.icons) iconEl.innerHTML = LM.icons.get("calendar");
    var pop = $("usageRangePopover");
    var startIn = $("usageRangeStart");
    var endIn = $("usageRangeEnd");
    var hint = $("usageRangeHint");
    if (!pop) return;

    function close() {
      pop.hidden = true;
      btn.setAttribute("aria-expanded", "false");
      customPopoverOpen = false;
    }
    function open() {
      var today = _serverTodayDate();
      // 默认：最近 7 天（今天-6 ~ 今天），或沿用已选自定义范围
      if (startIn) { startIn.max = today; if (!startIn.value) startIn.value = (state.customRange && state.customRange.start_date) || _addDays(today, -6); }
      if (endIn) { endIn.max = today; if (!endIn.value) endIn.value = (state.customRange && state.customRange.end_date) || today; }
      if (hint) { hint.textContent = "结束日期不能晚于今天（" + today + "）。"; hint.classList.remove("bad"); }
      // 定位到按钮下方
      var r = btn.getBoundingClientRect();
      pop.hidden = false;
      var pw = pop.offsetWidth, ph = pop.offsetHeight;
      var left = Math.min(r.right - pw, window.innerWidth - pw - 8);
      if (left < 8) left = 8;
      var top = r.bottom + 6;
      if (top + ph > window.innerHeight - 8) top = Math.max(8, r.top - ph - 6);
      pop.style.left = left + "px";
      pop.style.top = top + "px";
      btn.setAttribute("aria-expanded", "true");
      customPopoverOpen = true;
      if (endIn) endIn.focus();
    }
    function apply() {
      var s = startIn ? startIn.value : "";
      var e = endIn ? endIn.value : "";
      var today = _serverTodayDate();
      var bad = function (msg) { if (hint) { hint.textContent = msg; hint.classList.add("bad"); } return false; };
      if (!/^\d{4}-\d{2}-\d{2}$/.test(s) || !/^\d{4}-\d{2}-\d{2}$/.test(e)) return bad("请选择开始与结束日期。");
      if (s > e) return bad("开始日期不能晚于结束日期。");
      if (e > today) return bad("结束日期不能晚于今天（" + today + "）。");
      state.customRange = { start_date: s, end_date: e };
      if (usageRangeSeg) usageRangeSeg.set("__custom__"); // 无选中段（自定义由按钮承载）
      close();
      setDailyRangeMode("custom");
      // 按钮文案标注当前自定义范围
      var label = $("usageRangeCustomLabel");
      if (label) label.textContent = "自定义";
    }
    btn.addEventListener("click", function (ev) {
      ev.stopPropagation();
      if (customPopoverOpen) close(); else open();
    });
    var cancel = $("usageRangeCancel");
    if (cancel) cancel.addEventListener("click", close);
    var applyBtn = $("usageRangeApply");
    if (applyBtn) applyBtn.addEventListener("click", apply);
    if (endIn) endIn.addEventListener("keydown", function (ev) { if (ev.key === "Enter") apply(); });
    document.addEventListener("click", function (ev) {
      if (customPopoverOpen && !pop.contains(ev.target) && !btn.contains(ev.target)) close();
    });
    document.addEventListener("keydown", function (ev) {
      if (ev.key === "Escape" && customPopoverOpen) close();
    });
  }
  async function loadConfig() {
    /* 时间筛选控件先于 /api/config 创建——该端点是 loopback-only，
 手机走局域网 IP 访问得 403，此前筛选被放在 await 之后，403 直接进
 catch，两个 segmented 永远没被创建（手机看不到时间范围筛选）。
 现在：先用内置默认值渲染；config 成功后用服务器配置 set 同步选中项。 */
    try {
      var modeOptions = [
        { value: "today", label: "今天" },
        { value: "7d", label: "7 天" },
        { value: "30d", label: "30 天" },
        { value: "month", label: "本月" },
        { value: "all", label: "全部" },
      ];
      var rangeEl = $("usageRange");
      usageRangeSeg = rangeEl && LM.nav
        ? ui.segmented(rangeEl, modeOptions, state.dailyRangeMode, function (v) {
            state.dailyRangeMode = v;
            setDailyRangeMode(v);
          })
        : null;
      // 趋势粒度分段（按天 / 按小时）：小时档仅"今天"范围可用
      // 1.6 风险3：非今天范围直接禁用小时档并在 title 说明条件，
      // 避免"按小时"看似选中、实际仍绘制日图的错位
      var trendEl = $("usageTrendRange");
      usageTrendSeg = trendEl
        ? ui.segmented(trendEl, [
            { value: "day", label: "按天" },
            { value: "hour", label: "按小时", disabled: state.dailyRangeMode !== "today",
              title: "仅「今天」范围可用" },
          ], state.trendGran, function (v) {
            state.trendGran = v;
            renderUsageTrend();
          })
        : null;
      // 1.7 任务书 :76：缺口说明行点击 -> 跳监控历史页看缺口与事件
      var gapNoteBtn = $("usageGapNote");
      if (gapNoteBtn) gapNoteBtn.addEventListener("click", function () { LM.nav.showPage("history"); });
      // 自定义时间范围（日历图标按钮 + 弹层）
      initCustomRange();
      var gpuRangeEl = $("gpuRange");
      if (gpuRangeEl) {
        ui.segmented(gpuRangeEl, [
          { value: 15, label: "15 分钟" },
          { value: 60, label: "1 小时" },
          { value: 360, label: "6 小时" },
          { value: 1440, label: "24 小时" },
        ], state.gpuRangeMinutes, function (v) {
          state.gpuRangeMinutes = v;
          refreshGpuLive();
        });
      }
      // 推理性能页：Token 吞吐率范围（15分钟/1小时/6小时/24小时，默认 1 小时）
      var perfTpsEl = $("perfThroughputRange");
      perfTpsSeg = perfTpsEl
        ? ui.segmented(perfTpsEl, [
            { value: 15, label: "15 分钟" },
            { value: 60, label: "1 小时" },
            { value: 360, label: "6 小时" },
            { value: 1440, label: "24 小时" },
          ], state.throughputRangeMinutes, function (v) {
            state.throughputRangeMinutes = v;
            // 1.7 Iris：双图共享同一时间轴——延迟图（高级分析区）跟随吞吐窗口
            strataLatencyMinutes = v;
            refreshThroughput();
            refreshStrataLatency();
          })
        : null;
      // 推理性能页：MTP 范围（今天/7天/30天/全部，默认今天；控制整个 MTP Section）
      var perfMtpEl = $("perfMtpRange");
      perfMtpSeg = perfMtpEl
        ? ui.segmented(perfMtpEl, [
            { value: "today", label: "今天" },
            { value: "7", label: "7 天" },
            { value: "30", label: "30 天" },
            { value: "all", label: "全部" },
          ], state.mtpRange, function (v) {
            state.mtpRange = v;
            refreshMtpRange();
          })
        : null;
      // 1.5.0 B10：MTP 趋势粒度（日/周/月；分桶纯前端，切粒度用缓存重绘不重取数）
      var perfMtpGranEl = $("perfMtpGran");
      perfMtpGranSeg = perfMtpGranEl
        ? ui.segmented(perfMtpGranEl, [
            { value: "day", label: "按日" },
            { value: "week", label: "按周" },
            { value: "month", label: "按月" },
          ], state.mtpGran, function (v) {
            state.mtpGran = v;
            if (state.mtpData) applyMtpRange(state.mtpData);
          })
        : null;
      // 1.7 Iris：延迟分布范围选择器已移除——双图共享同一时间轴，窗口由
      // #perfThroughputRange 统一驱动（见上方 perfTpsSeg 回调，strataLatencyMinutes 随动）
      // 1.3.2：Strata PCIe 吞吐趋势范围（15分钟/1小时/6小时，默认 1 小时）
      var stHwEl = $("stHwTrendRange");
      if (stHwEl) {
        ui.segmented(stHwEl, [
          { value: 15, label: "15 分钟" },
          { value: 60, label: "1 小时" },
          { value: 360, label: "6 小时" },
        ], strataHwTrendMinutes, function (v) {
          strataHwTrendMinutes = v;
          refreshStrataHwTrend();
        });
      }
      // 1.3.2：最近请求"查看更多"
      var stReqMore = $("stReqMoreBtn");
      if (stReqMore) {
        stReqMore.addEventListener("click", function () { toggleStrataReqsMore(); });
      }
      // /api/config 是 loopback-only。远程（局域网 IP）客户端不发该请求，
      // 直接用内置默认值——手机 DevTools 网络面板不再出现 403。
      var c = LM.api.isLocal() ? await api.get("/api/config") : null;
      if (c && c.ui) {
        cfgUi.refreshIntervalSeconds = c.ui.refresh_interval_seconds || 2;
        cfgUi.dailyDefaultDays = c.ui.daily_default_days || 7;
        cfgUi.theme = c.ui.theme || "system";
        // 推理性能页：采集间隔（缺口阈值 = poll*3，新鲜度阈值 = 3*interval）
        if (c.collector && c.collector.poll_interval_seconds) {
          state.pollIntervalSec = c.collector.poll_interval_seconds;
        } else {
          state.pollIntervalSec = cfgUi.refreshIntervalSeconds;
        }
      }
      lastConfigUrl = (c && c.llama_server && c.llama_server.url) || "";
      var _su = $("ovServerUrl"); if (lastConfigUrl && _su) _su.textContent = lastConfigUrl.replace(/^https?:\/\//, "");
      setThemeMode(cfgUi.theme);
      // 服务器配置到达后同步 Usage 默认范围（set 只更新选中态，不触发 onChange）
      var defDays = cfgUi.dailyDefaultDays || 7;
      var serverDefault = defDays <= 1 ? "today" : defDays <= 7 ? "7d" :
        defDays <= 30 ? "30d" : defDays <= 62 ? "month" : "all";
      if (usageRangeSeg && serverDefault !== state.dailyRangeMode) {
        state.dailyRangeMode = serverDefault;
        usageRangeSeg.set(serverDefault);
        setDailyRangeMode(serverDefault);
      }
    } catch (e) {
      console.warn("config load failed (defaults used):", e.message || e);
      setThemeMode("system");
    }
  }

  function init() {
    // 导航图标（本地 SVG， + 品牌标识
    // 1.1.2：含移动端底栏 .mnav-icon（sheet-icon 在 navigation.js 内惰性处理）
    document.querySelectorAll(".nav-icon[data-icon], .mnav-icon[data-icon], .sheet-icon[data-icon]").forEach(function (el) {
      el.innerHTML = LM.icons.get(el.getAttribute("data-icon"));
    });
    // 1.1.3：Card Rows 用显式 class（mobile-card-table）驱动，不再依赖 :has()
    // （spec §143：显式 class 更健壮，旧 WebView2 也稳）。idempotent——
    // daily 表动态重渲染但 table-wrap 是静态 DOM，一次标记即可。
    document.querySelectorAll(".table-wrap").forEach(function (w) {
      if (w.querySelector("table.table-daily, table.table-gap, table.table-gap2, table.table-events")) {
        w.classList.add("mobile-card-table");
      }
    });
    var brand = $("brandIcon");
    if (brand) brand.innerHTML = LM.icons.brand();
    // 指标定义 InfoTooltip
    document.querySelectorAll(".info-tip-slot").forEach(function (el) {
      var tip = LM.ui.infoTip(el.getAttribute("data-tip"), el.getAttribute("data-align") === "right");
      el.replaceWith(tip);
    });
    // 导航点击
    document.querySelectorAll(".nav-item").forEach(function (b) {
      b.addEventListener("click", function () { LM.nav.showPage(b.getAttribute("data-page")); });
    });
    // 概览行动链接（审计发现点击无响应——
    // 重写 HTML 时丢失了处理器，这里用事件委托统一接管）
    document.querySelectorAll("a.link[data-goto]").forEach(function (a) {
      a.addEventListener("click", function (ev) {
        ev.preventDefault();
        var p = a.getAttribute("data-goto");
        if (p && document.getElementById("page-" + p)) LM.nav.showPage(p);
      });
    });
    LM.nav.initCompact();
    // 1.1.2：移动端底栏 + More Sheet + 长列表自动折叠（≤760px 收起 data-auto-fold）
    LM.nav.initMobileNav();
    (function () {
      // Round-8 §285：手机横屏（宽>760 但高≤480）同样走 Mobile 布局，
      // 两个条件任一命中即视为 mobile（与 CSS 媒体查询、charts.isMobile 一致）。
      var mq = window.matchMedia("(max-width: 760px)");
      var mqLand = window.matchMedia("(orientation: landscape) and (max-height: 480px)");
      function isMobileLayout() { return mq.matches || mqLand.matches; }
      function apply() {
        var folds = document.querySelectorAll("[data-auto-fold]");
        for (var i = 0; i < folds.length; i++) {
          folds[i].open = !isMobileLayout();
        }
        // Round-4：GPU 高级信息桌面/手机都默认折叠（§32-34）；
        // 用户手动展开过的（state.gpuAdvOpen 记录）在视口切换后保留，
        // 未交互过的保持折叠。
        var advs = document.querySelectorAll(".gpu-adv");
        for (var j = 0; j < advs.length; j++) {
          var u = advs[j].getAttribute("data-uuid") || "";
          advs[j].open = (u !== "" && state.gpuAdvOpen[u] === true);
        }
      }
      function bind(m) {
        if (typeof m.addEventListener === "function") m.addEventListener("change", apply);
        else if (typeof m.addListener === "function") m.addListener(apply);
      }
      bind(mq);
      bind(mqLand);
      apply();
    })();
    // 远程（局域网 IP）客户端没有可改的配置（/api/config 等 loopback-only）：
    // 桌面侧边栏「设置」入口隐藏；移动端 Overflow Sheet 里「设置」保留但禁用
    // （+ 远程只读状态行），比直接消失更能解释"为什么不能改"。
    if (!LM.api.isLocal()) {
      document.querySelectorAll('.nav-item[data-page="settings"]').forEach(function (b) {
        b.style.display = "none";
      });
      document.querySelectorAll('.sheet-item[data-page="settings"]').forEach(function (b) {
        b.disabled = true;
        b.classList.add("sheet-item-disabled");
        var t = b.querySelector(".sheet-title");
        if (t) t.textContent = "设置（远程只读）";
      });
      var remoteRow = $("moreSheetRemote");
      if (remoteRow) remoteRow.hidden = false;
    }
    // Settings 事件绑定（保存/重置/测试连接/dirty 标记/主题切换/自动启动/危险操作/更新）
    if (LM.settings && LM.settings.init) LM.settings.init();

    // 页面钩子（：进入页面时加载该页数据；隐藏页不跑其专属轮询）
    LM.nav.registerPage("overview", function () {
      // Round-6：概览页数据统一走 /api/overview 只读聚合端点（service/usage/
      // inference/system/gpus/integrity/attention 一次取齐，按域隔离渲染）。
      refreshOverview();
      // /api/status 仍驱动全局状态徽章 / 离线 InfoBar / 性能页摘要（与 overview 互补）。
      refreshStatus();
    });
    LM.nav.registerPage("usage", function () {
      charts.ensurePageCharts(["chartUsage"]);
      refreshDaily(); refreshUsageSummary(); refreshSummary();
      if (state.dailyRangeMode === "today" && state.trendGran === "hour") refreshTodayHourly();
    });
    LM.nav.registerPage("performance", function () {
      charts.ensurePageCharts(["chartTps", "chartMtp", "chartMtpPos", "chartPcie", "chartLatTrend"]);
      // 1.7 Iris：高级分析区（#perfAdvanced）内的并发图——折叠时 chart() 因
      // 容器无尺寸返回 null（惰性初始化），展开后回填初始化 + 用缓存数据渲染。
      // dataset 守卫防止重复进页叠加监听。
      var advEl = $("perfAdvanced");
      if (advEl && !advEl.dataset.concWired) {
        advEl.dataset.concWired = "1";
        advEl.addEventListener("toggle", function () {
          if (!advEl.open) return;
          charts.ensurePageCharts(["chartConc"]);
          renderConcChart();
        });
      }
      // Round 5 推理性能页：实时摘要 + 运行时 + 活跃Slot（status/runtime/slots 同源刷新）
      refreshStatus(); refreshRuntime();
      // Slot 监控（一次 /api/llama/slots 驱动：顶部活跃 Slot + 运行时活跃/总 Slot +
      // 当前序列长度 + 上下文上限兜底 + 下方 Slot 表）
      refreshSlots();
      // Token 吞吐率（当前范围）
      refreshThroughput();
      // MTP（当前范围，控制整个 Section）
      refreshMtpRange();
      // 1.3.2：Strata 延迟分布 + PCIe 吞吐趋势（仅 strata 后端）
      refreshStrataLatency();
      refreshStrataHwTrend();
      // 1.7 Iris：长上下文基线分桶表（高级分析区，仅 Strata；/api/perf/stats 全量聚合）
      if (state.provider === "strata") refreshAdvBuckets();
      // 1.3.2：llama.cpp Router 实例 + LoRA（仅 llama 后端）
      refreshLlamaRouter();
      refreshLlamaLora();
      // 模型与运行环境（静态；进页刷新即可，不高频轮询）
      if (LM.system) LM.system.refreshLlamaInfo();
    });
    // 1.4.0 性能分析页（配置档案 / 请求历史 / 对比 / 报告导出）
    LM.nav.registerPage("perf", function () {
      if (window.LM && LM.perf) LM.perf.show();
    });
    // 1.1 / Round-3 系统页（含新增 内存趋势 / 功耗趋势 图）
    LM.nav.registerPage("system", function () {
      charts.ensurePageCharts(["chartSysCpu", "chartSysMem", "chartSysDisk", "chartSysNet", "chartSysPower", "chartSysEnergy"]);
      if (LM.system) LM.system.init();
    });
    LM.nav.registerPage("gpu", function () {
      charts.ensurePageCharts(["chartGpuUtil", "chartGpuPower", "chartGpuTemp", "chartGpuFan", "chartGpuClock", "chartGpuEnergy"]);
      refreshGpuStatus(); refreshGpuLive(); refreshGpuDaily();
      // 1.7 Iris：最近请求 + 设备级事件——仅进页刷新（数据变化慢，不加 2s 轮询）
      loadGpuRecentRequests(); loadGpuEvents();
    });
    LM.nav.registerPage("history", function () {
      charts.ensurePageCharts(["chartHistoryTrend"]);
      if (!$("historyRange").dataset.wired) initHistoryRange();
      bindHistoryExports();
      refreshHistoryNow();
    });
    LM.nav.registerPage("settings", function () {
      if (!LM.settings.isLoaded()) LM.settings.loadSettings();
      else LM.settings.loadAppIntegration();
      // v1.7：设置「关于」分组 →「版本与诊断」卡同步（loadAbout 回写关于页
      // 常驻元素 + 设置卡，低频只读，进页刷新一次）
      LM.settings.loadAbout();
    });
    LM.nav.registerPage("about", function () {
      LM.settings.loadAbout();
    });

    // 轮询任务注册（页面作用域——1.2 起统一 2s 节奏：
    // 所有页面数据更新与后端采集（2s）对齐；可见性策略保留：hidden 页跳过）
    // 1.5.0 阶段三（C1/C3 修复）：页面专属任务声明 pages 白名单——
    // LM.nav 切页时 LM.poll.setPage 停/续计时器，不再 28 个任务全局常跑；
    // 状态栏依赖（status/runtime/updates）保持全局。
    var R = Math.max(1, cfgUi.refreshIntervalSeconds) * 1000;
    // 状态类（全局：状态条/离线横幅依赖，任何页可见时都跑）
    LM.poll.register("status", { intervalMs: R, visibleOnly: true, run: refreshStatus });
    LM.poll.register("runtime", { intervalMs: R, visibleOnly: true, run: refreshRuntime });
    // 1.5.0 C10 修复：/api/gpu/status 只渲染 GPU 页元素（gpuCards/gpuPageState/
    // gpuDriverVer 等），原全局 2s 轮询在其它页白拉数据 -> 页面作用域
    LM.poll.register("gpuStatus", { intervalMs: R, visibleOnly: true, pages: ["gpu"], run: refreshGpuStatus });
    // Round-6 概览页：/api/overview 只读聚合端点（前台 R 默认 2s，hidden 页不跑；
    // 各域在端点内已有自身新鲜度，前端单节奏取齐）。竞态由 refreshOverview 的 gen 守卫。
    LM.poll.register("overview", {
      intervalMs: R, visibleIntervalMs: R, visibleOnly: true, pages: ["overview"],
      run: function () { if (LM.nav.currentPage() === "overview") return refreshOverview(); },
    });
    // 摘要/质量（Overview bootstrap + Usage/History 共用；1.5.0 C9 修复：
    // visibleOnly:false 每 2s 全局空转 -> 收敛到消费页面 + 隐藏跳过）
    LM.poll.register("summary", { intervalMs: 2000, visibleIntervalMs: 2000, visibleOnly: true, pages: ["overview", "usage"], run: function () {
      // 1.6 阶段五：概览首载后 6 项卡片由 /api/overview 驱动（renderSummaryCards 的 ovLoaded 守卫），
      // /api/summary 在概览页空转 → 跳过（端点去重；bootstrap 期 ovLoaded=false 不受影响，
      // 离开概览页守卫自动解除）。基线：概览 8 端点 → 稳态 5。
      if (LM.nav.currentPage() === "overview" && ovLoaded) return;
      return refreshSummary();
    } });
    LM.poll.register("dataQuality", { intervalMs: 2000, visibleIntervalMs: 2000, visibleOnly: true, pages: ["overview", "usage", "history"], run: function () {
      // 1.6 阶段五：概览 dq* 元素仅 bootstrap 填充（renderDataQuality 的 ovLoaded 守卫），
      // 之后 /api/overview.integrity 驱动 → 概览页跳过 quality+health 两请求（同上）。
      if (LM.nav.currentPage() === "overview" && ovLoaded) return;
      return refreshDataQuality();
    } });
    // Round-5 History 页：页面作用域轮询（hidden 页不跑，§296-304）。
    // 仅前台 2s（visibleOnly，hidden 页暂停）；soft 刷新（hard=false，不清屏，慢 API 下不闪烁）。
    // 进页 + 切 Range/Filter 时立即硬刷新（applyHistoryRange(true)）。
    LM.poll.register("history", {
      intervalMs: 2000, visibleIntervalMs: 2000, visibleOnly: true, pages: ["history"],
      run: function () { if (LM.nav.currentPage() === "history") return refreshHistoryNow(false); },
    });
    // 页面专属（hidden page 不轮询，避免跨页重复请求）
    // Round 5 推理性能页：吞吐率图（前台 R 默认 2s，hidden 页暂停；§215）
    LM.poll.register("throughput", {
      intervalMs: 2000, visibleIntervalMs: R, visibleOnly: true, pages: ["performance"],
      run: function () { if (LM.nav.currentPage() === "performance") return refreshThroughput(); },
    });
    // Slot 监控（§217 前台 R 默认 2s；拉取 /api/llama/slots 一次，驱动顶部活跃 Slot +
    // 运行时「活跃/总 Slot」+「当前序列长度」+ 下方 Slot 表/卡，避免多处重复请求）
    LM.poll.register("perfSlots", {
      intervalMs: 2000, visibleIntervalMs: R, visibleOnly: true, pages: ["performance"],
      run: function () { if (LM.nav.currentPage() === "performance") return refreshSlots(); },
    });
    // 模型与运行环境（§216 静态：进页刷新 + 低频轮询兜底 server 重启/换模型；
    // 1.3.0：Strata 后端由 strataLive 驱动 F 段，这里跳过避免互相覆盖）
    LM.poll.register("perfModel", {
      intervalMs: 2000, visibleIntervalMs: 2000, visibleOnly: true, pages: ["performance"],
      run: function () {
        if (LM.nav.currentPage() === "performance" && LM.system && state.provider !== "strata") {
          return LM.system.refreshLlamaInfo();
        }
      },
    });
    // 1.3.0：Strata 实时监控（性能页专属段 G-J + Slot + 模型环境；仅 strata 后端）
    LM.poll.register("strataLive", {
      intervalMs: 2000, visibleIntervalMs: 2000, visibleOnly: true, pages: ["performance"],
      run: function () {
        if (LM.nav.currentPage() === "performance" && state.provider === "strata") {
          return refreshStrataLive();
        }
      },
    });
    // 1.3.3 §21/§22：实时主入口（前台 1s，2s 超时，no-store）——性能页
    // "当前状态"区块（strata G 段 / llama 活跃 Slot）+ 新鲜度 badge 的单一
    // 驱动任务。仅性能页前台运行（hidden 页不轮询，避免跨页重复请求）。
    LM.poll.register("realtime", {
      intervalMs: 1000, visibleIntervalMs: 1000, visibleOnly: true, pages: ["performance"],
      run: function () {
        if (LM.nav.currentPage() === "performance") {
          return refreshRealtime();
        }
      },
    });
    // 1.3.2：Strata 延迟分布（histogram 聚合；30s 慢节奏，仅性能页前台 + strata）
    LM.poll.register("strataLatency", {
      intervalMs: 2000, visibleIntervalMs: 30000, visibleOnly: true, pages: ["performance"],
      run: function () {
        if (LM.nav.currentPage() === "performance" && state.provider === "strata") {
          return refreshStrataLatency();
        }
      },
    });
    // 1.3.2：Strata PCIe 吞吐趋势（15s 采样落库；30s 慢节奏，仅性能页前台 + strata）
    LM.poll.register("strataHwTrend", {
      intervalMs: 2000, visibleIntervalMs: 30000, visibleOnly: true, pages: ["performance"],
      run: function () {
        if (LM.nav.currentPage() === "performance" && state.provider === "strata") {
          return refreshStrataHwTrend();
        }
      },
    });
    // 1.3.2：llama.cpp Router 实例 + SSE 事件（30s 慢节奏，仅性能页前台 + llama）
    LM.poll.register("llamaRouter", {
      intervalMs: 2000, visibleIntervalMs: 30000, visibleOnly: true, pages: ["performance"],
      run: function () {
        if (LM.nav.currentPage() === "performance" && state.provider === "llamacpp") {
          return refreshLlamaRouter();
        }
      },
    });
    // 1.3.2：llama.cpp LoRA（5 分钟后端节流；前端 30s 慢节奏兜底，仅性能页前台 + llama）
    LM.poll.register("llamaLora", {
      intervalMs: 2000, visibleIntervalMs: 30000, visibleOnly: true, pages: ["performance"],
      run: function () {
        if (LM.nav.currentPage() === "performance" && state.provider === "llamacpp") {
          return refreshLlamaLora();
        }
      },
    });
    // MTP 区间（§218-§220：today 快更，历史 60s；仅性能页前台；1.3.0：Strata 无 MTP 段）
    // 1.5.0 A12 修复：原两分支相同（死分支），「历史 60s」从未实现——
    // 现按 state.mtpRange 动态切换间隔（poll.update 即时生效，无需刷新页面）。
    var mtpRangeTask = LM.poll.register("mtpRange", {
      intervalMs: 2000, visibleIntervalMs: 2000, visibleOnly: true, pages: ["performance"],
      run: function () {
        if (LM.nav.currentPage() !== "performance" || state.provider === "strata") return;
        var wantMs = state.mtpRange === "today" ? 2000 : 60000;
        if (mtpRangeTask && mtpRangeTask.intervalMs !== wantMs) {
          LM.poll.update("mtpRange", { intervalMs: wantMs, visibleIntervalMs: wantMs });
        }
        return refreshMtpRange();
      },
    });
    // 1.5.0 B4：性能分析页（perf）自动刷新（12s，规格 10~15s）——LM.perf.refreshAuto：
    // 筛选/分页/对比/滚动保留；隐藏页不跑（visibleOnly + 页面作用域双保险）。
    // 注意页面名是 "perf"（性能分析，#page-perf，perf.js 请求历史/对比/报告），
    // 不是 "performance"（性能，#page-performance，TPS/MTP/PCIe 图表页）。
    LM.poll.register("perfAuto", {
      intervalMs: 12000, visibleIntervalMs: 12000, visibleOnly: true, pages: ["perf"],
      run: function () {
        if (LM.nav.currentPage() === "perf" && LM.perf && LM.perf.refreshAuto) {
          return LM.perf.refreshAuto();
        }
      },
    });
    // Overview 摘要的「Draft Token 接受率」三态（/api/mtp 今天）。
    // 1.5.0 C9 修复：renderOvMtpRate 在 ovLoaded 后丢弃输出（bootstrap-only），
    // 原任意页 2s 空转 -> 收敛 overview 页 + 首载后暂停（refreshOverview 内）。
    LM.poll.register("mtp", {
      intervalMs: 2000, visibleIntervalMs: 2000, visibleOnly: true, pages: ["overview"], run: refreshMtp,
    });
    // 1.5.0 A1 修复：daily poller 原 `return refreshDaily()` 先行，下方 usage
    // 附加刷新（usage-summary/today-hourly）是永不可达死代码 -> 合并 Promise.all。
    LM.poll.register("daily", {
      intervalMs: 2000, visibleIntervalMs: 2000, visibleOnly: true, pages: ["usage"],
      run: function () {
        var p = LM.nav.currentPage();
        // Round 5：performance 页的吞吐/MTP 改由 /api/throughput + /api/mtp/range
        // 独立驱动（throughput / mtpRange poller），不再依赖 /api/daily——
        // 去掉 performance，避免该页停留时多余的全量 daily 请求（Network 门 §276）。
        // 1.6 阶段五：历史页（index.html:1553 起）无任何 daily* 元素，refreshDaily 在该页
        // 纯空转 → 移除 history（基线：历史页 -4 req/10s）。
        // 用量页：使用汇总卡 + 今天逐小时 随 daily 轮询一起刷新（保持前台新鲜）
        if (p === "usage") {
          var extra = [refreshUsageSummary()];
          if (state.dailyRangeMode === "today" && state.trendGran === "hour") extra.push(refreshTodayHourly());
          return Promise.all([refreshDaily()].concat(extra));
        }
      },
    });
    LM.poll.register("gpuLive", {
      intervalMs: 2000, visibleIntervalMs: 2000, visibleOnly: true, pages: ["gpu"],
      run: function () { if (LM.nav.currentPage() === "gpu") return refreshGpuLive(); },
    });
    LM.poll.register("gpuDaily", {
      intervalMs: 2000, visibleIntervalMs: 2000, visibleOnly: true, pages: ["gpu"],
      run: function () { if (LM.nav.currentPage() === "gpu") return refreshGpuDaily(); },
    });
    // 1.1 系统监控（页面作用域；四个域各自独立轮询、各自 catch）
    LM.poll.register("sysStatus", {
      intervalMs: R, visibleIntervalMs: R, visibleOnly: true, pages: ["system", "overview"],
      run: function () {
        if (!LM.system) return;
        var p = LM.nav.currentPage();
        // 1.6 阶段五：概览首载后主机面板由 /api/overview.system 驱动（renderOvSystem），
        // /api/system/status 在概览页空转 → 跳过（bootstrap 期不受影响，离页自动恢复）。
        if (p === "overview" && ovLoaded) return;
        if (p === "system" || p === "overview") {
          // 系统页：刷新后重绘逻辑处理器 Heat Grid（per-core 是 live-only，须随 status 节奏更新）
          return LM.system.refreshStatus().then(function () {
            if (LM.nav.currentPage() === "system") LM.system.renderCoreHeat();
          });
        }
      },
    });
    LM.poll.register("sysLive", {
      intervalMs: 2000, visibleIntervalMs: 2000, visibleOnly: true, pages: ["system"],
      run: function () {
        if (!LM.system) return;
        if (LM.nav.currentPage() === "system") return LM.system.refreshLive();
      },
    });
    // Round-3：网络接口列表（低频刷新，保持"自动=默认路由主接口"与选择器同步）
    LM.poll.register("sysNetIface", {
      intervalMs: 2000, visibleIntervalMs: 2000, visibleOnly: true, pages: ["system"],
      run: function () {
        if (!LM.system) return;
        if (LM.nav.currentPage() === "system") return LM.system.refreshNetworkInterfaces();
      },
    });
    LM.poll.register("sysSensors", {
      intervalMs: 2000, visibleIntervalMs: 2000, visibleOnly: true, pages: ["system", "settings"],
      run: function () {
        if (!LM.system) return;
        var p = LM.nav.currentPage();
        // v1.7：设置分组「检测与采样」（旧 system 分区并入 detect）
        if (p === "system" || (p === "settings" && LM.settings.activeSection() === "detect")) {
          return LM.system.refreshSensors();
        }
      },
    });
    LM.poll.register("sysInventory", {
      intervalMs: 2000, visibleIntervalMs: 2000, visibleOnly: true, pages: ["system"],
      run: function () {
        if (!LM.system) return;
        if (LM.nav.currentPage() === "system") return LM.system.refreshInventory(false);
      },
    });
    // Round 5：模型/Slot 由 perfSlots + perfModel 两个独立 poller 负责
    // （Slot 前台 R 默认 2s 实时；Model 静态低频），不再共用单一双请求。
    // History 页事件/缺口由 "history" poller 负责（见上），旧的 "events" poller 已移除。
    // Updates：30s 全局（驱动横幅） + 1s 仅在 Updates 分区（下载进度，UI-023 统一进调度器）
    // /api/update/* 是 loopback-only——手机（局域网 IP）访问得 403。
    // loadUpdateStatus 内部已 catch 并区分 403（静默），这里不变。
    LM.poll.register("updates", { intervalMs: 30000, visibleOnly: false, run: LM.settings.loadUpdateStatus });
    LM.poll.register("updatesProgress", {
      intervalMs: 1000, visibleOnly: true, pages: ["settings"],
      run: function () {
        // v1.7：设置分组「关于」（旧 updates 分区并入 about）
        if (LM.nav.currentPage() === "settings" && LM.settings.activeSection() === "about") {
          return LM.settings.loadUpdateStatus();
        }
      },
    });

    (async function () {
      await loadConfig();
      // 1.5.0 A2 修复：ui.refresh_interval_seconds 热应用——原 R 在
      // await loadConfig() 之前求值（恒为默认 2000ms），改配置无效。
      // 配置加载后经 LM.poll.update 同步 5 个 R 驱动任务（要求 2：免刷新页面）。
      applyRefreshInterval();
      LM.poll.bindBrowserVisibility();
      // 初始加载：Overview 是默认页——其数据刷新由 showPage 的 onShow 钩子统一触发
      // （避免双重 fetch）；这里只预热 Usage 图表数据与更新状态横幅。
      refreshDaily();
      LM.settings.loadUpdateStatus();
      LM.nav.showPage("overview");
      LM.poll.startAll();
    })();
  }

  // 1.5.0 A2：R 驱动任务（status/runtime/gpuStatus/overview/sysStatus）的
  // 间隔与当前 cfgUi.refreshIntervalSeconds 同步。注册时 R 已按默认值求值，
  // loadConfig 之后（及设置保存后）调用本函数热应用新间隔——无需刷新页面。
  // 注意：两函数必须位于 IIFE 顶层（init 之外）——下方 LM.app 导出字面量在
  // IIFE 执行期（init 调用前）求值并引用 applyConfigHot；函数声明若留在
  // init 内会 ReferenceError，整个 IIFE 中断、init 永不执行（1.5.0 修复）。
  function applyRefreshInterval() {
    var R2 = Math.max(1, cfgUi.refreshIntervalSeconds) * 1000;
    ["status", "runtime", "gpuStatus"].forEach(function (n) {
      LM.poll.update(n, { intervalMs: R2 });
    });
    LM.poll.update("overview", { intervalMs: R2, visibleIntervalMs: R2 });
    LM.poll.update("sysStatus", { intervalMs: R2, visibleIntervalMs: R2 });
  }

  // 1.5.0 阶段三（配置热生效联动）：设置保存成功（PUT /api/config，阶段二
  // RuntimeConfigManager）后由 settings.js 调用——重读 /api/config，把前端
  // 消费的两个间隔字段热应用到轮询器：ui.refresh_interval_seconds（5 个
  // R 驱动任务经 applyRefreshInterval）与 collector.poll_interval_seconds
  // （state.pollIntervalSec，新鲜度 3x/10x 阈值口径）。免刷新页面；失败
  // 保留旧间隔（下轮保存/加载再试）。同样必须位于 IIFE 顶层（见上注）。
  async function applyConfigHot() {
    try {
      var c = LM.api.isLocal() ? await api.get("/api/config") : null;
      if (!c) return;
      if (c.ui && c.ui.refresh_interval_seconds) {
        cfgUi.refreshIntervalSeconds = c.ui.refresh_interval_seconds;
      }
      if (c.collector && c.collector.poll_interval_seconds) {
        state.pollIntervalSec = c.collector.poll_interval_seconds;
      } else {
        state.pollIntervalSec = cfgUi.refreshIntervalSeconds;
      }
      applyRefreshInterval();
    } catch (e) {
      console.warn("config hot-apply failed (keeping old intervals):", e.message || e);
    }
  }

  window.LM = window.LM || {};
  LM.app = {
    init: init,
    applyTheme: function (mode) { setThemeMode(mode); },
    applyConfigHot: applyConfigHot,
    refreshLiveNow: function () { return refreshThroughput(); },
    refreshThroughputNow: function () { return refreshThroughput(); },
    refreshSummaryNow: function () { refreshSummary(); },
    refreshDailyNow: function () { refreshDaily(); },
    refreshMtpNow: function () { refreshMtp(); },
    refreshDataQualityNow: function () { refreshDataQuality(); },
    refreshEventsNow: function () { if (LM.nav.currentPage() === "history") return refreshHistoryNow(false); },
    // 1.6 阶段四：phase 中文化纯函数导出仅供 check_frontend 单测
    _phaseLabel: _phaseLabel,
    // 1.6.0 问题4 + 验收②：soft 保留范围/分块拉取纯函数导出仅供 check_frontend 单测
    _histSoftLimit: _histSoftLimit,
    _histFetchChunks: _histFetchChunks,
    // §12-③④：上下文显示纯函数 + 渲染验收钩子（仅供 check_frontend）
    _slotMaxSeq: _slotMaxSeq,
    _ovContextView: _ovContextView,
    _renderCurrentSequence: renderCurrentSequence,
    _setCtxTestState: _setCtxTestState,
    // 1.6.0 问题6：Strata 活跃 Slot 纯函数导出仅供 check_frontend 单测
    _strataActiveSlots: _strataActiveSlots,
    // §12-R2（§3）：暴露 state 供 check_frontend 异步竞态测试（仅供单测）
    _state: state,
    _refreshUsageSummaryNow: function () { return refreshUsageSummary(); },
    _refreshGpuLiveNow: function () { return refreshGpuLive(); },
    // 设置页"服务器"卡复用已有 /api/status 轮询状态
    // （不额外高频探测）。返回 {status:'unknown'|'online'|'offline', url}
    serverConnectionState: function () {
      return {
        status: state.online === true ? "online" : state.online === false ? "offline" : "unknown",
        url: state.serverUrlText || "",
      };
    },
  };

  
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
