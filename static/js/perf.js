/* ============================================================
  TokenMonitor — 性能分析页（1.4.0；1.4.1 统计增强）
  配置档案（perf_config_profiles）+ 请求级长期历史（perf_requests）
  + 两档案参数/性能对比 + 性能报告（Markdown 导出）。

  数据源：GET /api/perf/configs、GET /api/perf/requests、
  GET /api/perf/stats（1.4.1 服务端全量聚合：中位数/P95/分桶/相关性）、
  GET /api/strata/hardware-trend（硬件与能效，近 24h 窗口）；
  编辑元数据：PUT /api/perf/configs/{id}/meta（loopback-only）。

  口径说明（与后端 strata_perf.py compute_stats 一致）：
  - 统计一律来自服务端对筛选窗口内**全量**行的聚合（分页接口仅用于展示），
    保证"中位数/P95/样本数"口径准确；
  - 草稿接受率 = sum(drafts_accepted)/sum(drafts_offered)（跨请求加权，
    不是各请求接受率的算术平均）；
  - 对比表只列**两份档案都声明过的键**中值不同者 + 单侧缺失键（标"—"）；
  - 相关性为 Pearson r：样本 <3 或任一侧方差为 0 时不计算（显示"—"），
    相关不等于因果；样本不足/条件不可比时明确提示。
  ============================================================ */
(function () {
  "use strict";

  function $(id) { return document.getElementById(id); }

  var RANGES = [
    { value: "24h", label: "24 小时" },
    { value: "7d", label: "7 天" },
    { value: "30d", label: "30 天" },
    { value: "all", label: "全部" },
    { value: "custom", label: "自定义" },
  ];

  var RANGE_HOURS = { "24h": 24, "7d": 168, "30d": 720 };

  /* 配置键 → 中文显示名（顺序 = 对比表/报告展示顺序） */
  var CFG_LABELS = [
    ["model", "模型"],
    ["engine_version", "引擎版本"],
    ["context", "上下文窗口"],
    ["kv", "KV 缓存类型"],
    ["kv_resident", "KV 常驻 Token"],
    ["spec", "投机 Token 数"],
    ["mtp_max", "MTP 最大"],
    ["spec_min_p", "投机 min-p"],
    ["drafting", "Draft 方式"],
    ["lookup", "Lookup"],
    ["prefill_cap", "Prefill 上限"],
    ["prefill_stages", "Prefill 级数"],
    ["prefill_pipe", "Prefill 流水线"],
    ["expert_slots", "专家槽位"],
    ["experts", "专家数"],
    ["expert_cache_mib", "专家缓存 MiB"],
    ["expert_slots_primary", "主专家槽位"],
    ["expert_cache_primary_mib", "主专家缓存 MiB"],
    ["pool_workers", "Pool workers"],
    ["pcie_frac", "PCIe 占比"],
    ["conversation_cache_mib", "会话缓存 MiB"],
    ["conversation_cache_slots", "会话缓存槽位"],
    ["conversation_cache_min_free_mib", "会话缓存最小空闲 MiB"],
    ["conversation_cache_min_tokens", "会话缓存最小 Token"],
    ["cvec", "CVec"],
    ["vram_elastic", "VRAM 弹性"],
    ["stream_all_min", "Stream all min"],
    ["tail_role_token", "Tail role token"],
    ["logit_bias", "Logit bias"],
    ["devices", "设备"],
    ["ram_total", "RAM 总量"],
  ];

  /* 相关性指标对（键 = /api/perf/stats correlations 字段） */
  var CORR_LABELS = [
    ["accept_vs_decode", "草稿接受率 vs Decode 速度"],
    ["reuse_vs_prefill", "缓存读取率 vs Prefill 速度"],
    ["hit_vs_decode", "专家命中率 vs Decode 速度"],
    ["pcie_vs_decode", "PCIe 占用 vs Decode 速度"],
  ];

  var state = {
    bound: false,
    unsupported: null, // 1.6 #7：无请求级能力时的原因文案；null=有能力/未知
    range: "7d",
    customStart: "",   // "YYYY-MM-DD"（range === "custom" 时生效）
    customEnd: "",
    configs: [],
    requests: [],
    total: 0,
    offset: 0,
    limit: 200,
    reqSeq: 0,          // 1.6 #8：请求序号——丢弃过期响应（如筛选重置后仍在途的旧页）
    moreLoading: false, // 1.6 #8：load-more 在途标志（防并发重复加载）
    moreSeq: 0,         // 1.6.0 RC二节②：加载更多链代次——moreLoading 由自身代次复位，不受 reqSeq 被 refreshAuto/重置抢跑影响
    profileFilter: "",
    compare: [],
    view: "compare",    // 1.7：当前分析视图（compare/timeline/requests/report）
    expandedReqs: {},   // 1.7：已展开请求行的 key 集合（reqKey）
    stats: null,       // /api/perf/stats 的 stats 块（服务端全量聚合）
    truncated: false,  // 统计行数达到 50000 上限被截断
    baseline: "",       // 1.6 #9：基线档案 id（""=不传，后端按 1.4.2 语义回退）
    baselineStats: null, // 1.4.2：选定档案时的同窗全量基线（/api/perf/stats 的 baseline 块）
    filters: { finish: "", instance_id: "", reuse: "" }, // 1.4.2：请求级筛选
    events: [],        // 1.4.2：配置变更时间线（/api/perf/config-events）
    hardware: [],      // /api/strata/hardware-trend 近 24h 序列（非 Strata 时为空）
    loading: 0,         // 1.6.0 RC二节③：刷新计数（用户操作可并发，不再互相吞掉）
    editing: null, // { id, field: "name"|"note" } 内联编辑态
    /* 1.6 风险2：失败保留与过期响应防护 */
    statsSeq: 0,          // stats 序号——筛选切换后丢弃在途旧参数响应
    eventsSeq: 0,         // 1.6.0 验收③：配置时间线序号——范围切换后丢弃在途旧响应（7d 后到覆盖 30d 时间线/基线）
    cycleOk: 0,           // 本轮刷新成功域数（refresh/refreshAuto 重置）
    failedDomains: {},    // 域 → 最近失败时刻（configs/stats/hardware/events/requests）
    failedAt: 0,          // 最近一次失败时刻（0 = 当前无失败域）
    lastGoodFilterKey: "",  // 上次成功 stats 对应的用户筛选快照（filterKey）
    lastGoodStats: null,  // 上次成功的 stats/truncated/baselineStats（同筛选失败时保留）
    lastGoodTruncated: false,
    lastGoodBaselineStats: null,
    /* 1.6 阶段二：配置详情面板 + 请求历史服务端排序 */
    detailId: null,       // 详情面板当前档案 id（null=未选，显示引导）
    sortKey: "",          // 请求历史排序列（服务端排序=完整筛选集口径）
    sortOrder: "desc",    // desc/asc
  };

  /* ---------- 格式化 ---------- */

  function pad2(n) { return (n < 10 ? "0" : "") + n; }

  function fmtTs(ts, full) {
    if (ts === null || ts === undefined || isNaN(ts)) return "—";
    var d = new Date(ts * 1000);
    var s = d.getFullYear() + "-" + pad2(d.getMonth() + 1) + "-" + pad2(d.getDate());
    if (full) return s + " " + pad2(d.getHours()) + ":" + pad2(d.getMinutes()) + ":" + pad2(d.getSeconds());
    return s + " " + pad2(d.getHours()) + ":" + pad2(d.getMinutes());
  }

  function fmtNum(v, digits) {
    if (v === null || v === undefined || v === "" || isNaN(v)) return "—";
    var n = Number(v);
    if (digits !== undefined) return n.toFixed(digits);
    if (Number.isInteger(n)) return n.toLocaleString("zh-CN");
    return n.toFixed(2);
  }

  function fmtPct(v) {
    if (v === null || v === undefined || isNaN(v)) return "—";
    return (Number(v) * 100).toFixed(1) + "%";
  }

  /* 1.6 阶段一·修复6：自然中文时长（任务书：不再用 "X min Y s" 混排）。 */
  function fmtDur(v) {
    if (v === null || v === undefined || isNaN(v)) return "—";
    var s = Math.max(0, Math.round(Number(v)));
    if (s < 60) return s + " 秒";
    var m = Math.floor(s / 60);
    if (m < 60) return m + " 分钟";
    var h = Math.floor(m / 60);
    if (h < 24) return (m % 60) ? h + " 小时 " + (m % 60) + " 分钟" : h + " 小时";
    var d = Math.floor(h / 24);
    return (h % 24) ? d + " 天 " + (h % 24) + " 小时" : d + " 天";
  }

  /* 显存：strata_hardware.gpu_mem_used 为字节（与 Strata 遥测/假服务器一致） */
  function fmtMemBytes(bytes) {
    if (bytes === null || bytes === undefined || isNaN(bytes)) return "—";
    var gib = Number(bytes) / (1024 * 1024 * 1024);
    if (gib >= 1) return gib.toFixed(1) + " GiB";
    return (Number(bytes) / (1024 * 1024)).toFixed(0) + " MiB";
  }

  function esc(s) {
    return String(s === null || s === undefined ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  /* ---------- 时间范围 ---------- */

  /* 当前筛选窗口 → { start, end }（epoch 秒；null = 不限）。
     自定义：本地自然日左闭右开区间 [开始日 00:00, 次日 00:00)——后端
     start_ts < end；1.6 审查修复：旧版 +86399s 会漏掉结束日 23:59:59.500
     这类毫秒级请求。
     1.6 #9：先对起止日期排序再构造边界——旧版对时间戳对调，反选时
     起点落在晚日 23:59:59 而非早日 00:00。 */
  function bounds() {
    if (state.range === "custom") {
      var sd = state.customStart || "", ed = state.customEnd || "";
      if (sd && ed && ed < sd) { var td = sd; sd = ed; ed = td; }
      var s = sd ? new Date(sd + "T00:00:00").getTime() / 1000 : null;
      var e = ed ? new Date(ed + "T00:00:00").getTime() / 1000 + 86400 : null;
      return { start: s, end: e };
    }
    if (state.range === "all") return { start: null, end: null };
    return { start: Date.now() / 1000 - (RANGE_HOURS[state.range] || 168) * 3600, end: null };
  }

  function rangeStart() { return bounds().start; }

  function rangeLabel() {
    if (state.range === "custom") {
      if (!state.customStart && !state.customEnd) return "自定义（未选择日期）";
      return "自定义 " + (state.customStart || "…") + " → " + (state.customEnd || "…");
    }
    if (state.range === "all") return "全部历史";
    return { "24h": "近 24 小时", "7d": "近 7 天", "30d": "近 30 天" }[state.range] || state.range;
  }

  /* 报告/能效估算用的窗口时长（秒）；无界时退化为硬件序列跨度。 */
  function rangeSeconds() {
    var b = bounds();
    var end = b.end !== null ? b.end : Date.now() / 1000;
    if (b.start !== null) return Math.max(1, end - b.start);
    var rows = state.hardware || [];
    if (rows.length >= 2) {
      var first = Number(rows[0].timestamp), last = Number(rows[rows.length - 1].timestamp);
      if (isFinite(first) && isFinite(last) && last > first) return last - first;
    }
    return null; // "全部"且无硬件序列 → 时长未知，能效不估算
  }

  /* ---------- 数据加载 ---------- */

  /* 1.6 风险2：域级成功/失败标记——failedDomains 驱动「刷新失败」提示条；
     cycleOk 供 refresh/refreshAuto 判定「整轮全败 → 不动 DOM（保编辑/滚动/选中）」 */
  function markOk(domain) {
    state.cycleOk++;
    delete state.failedDomains[domain];
    if (!Object.keys(state.failedDomains).length) state.failedAt = 0;
  }

  function markFailed(domain) {
    state.failedDomains[domain] = Date.now();
    state.failedAt = Date.now();
  }

  function loadConfigs() {
    return LM.api.get("/api/perf/configs").then(function (data) {
      state.configs = (data && data.configs) || [];
      /* 1.6 #7：能力探测——后端无请求级数据时记下原因，refresh/refreshAuto
         随即只发本探测（停掉其余四个无效请求）；请求失败不动 unsupported
         （请求失败 ≠ 无能力，避免误报横幅） */
      var cap = data && data.capability;
      state.unsupported = (cap && cap.request_level === false)
        ? (cap.reason || "当前后端不提供请求级数据")
        : null;
      markOk("configs");
      /* 1.6.0 三节「详情面板默认选中」：首载/当前选中失效时回退首条档案——
         原行为占位文案「点击左侧档案行查看…」，右侧面板长期空白。
         用户点击行后 state.detailId 即用户选择，不再被覆盖。 */
      if (state.configs.length) {
        var selValid = state.configs.some(function (x) { return x.id === state.detailId; });
        if (!selValid) state.detailId = state.configs[0].id;
      }
    }).catch(function () {
      /* 1.6 风险2：失败保留上次成功列表（首载失败 = 初始空数组，行为不变） */
      markFailed("configs");
    });
  }

  /* 返回不带前导 "?" 的参数串；调用方按自身 URL 形态选择 "?" 或 "&" 连接。 */
  function filterQuery(extra) {
    var b = bounds();
    var params = [];
    if (b.start !== null) params.push("start=" + b.start);
    if (b.end !== null) params.push("end=" + b.end);
    if (state.profileFilter) params.push("profile_id=" + encodeURIComponent(state.profileFilter));
    if (state.filters.finish) params.push("finish=" + encodeURIComponent(state.filters.finish));
    if (state.filters.instance_id) params.push("instance_id=" + encodeURIComponent(state.filters.instance_id));
    if (state.filters.reuse) params.push("reuse=" + encodeURIComponent(state.filters.reuse));
    if (extra) params.push(extra);
    return params.join("&");
  }

  /* 1.6 风险2：用户筛选状态快照——相对范围的 start 是墙钟派生值
     （每次调用都变），不能用 qs 字符串判断"同一筛选"；只比较用户可控
     的档位/自定义日期/档案/结束原因/实例/复用/基线 */
  function filterKey() {
    return [state.range, state.customStart, state.customEnd, state.profileFilter,
      state.baseline, state.filters.finish, state.filters.instance_id,
      state.filters.reuse].join("\u0001");
  }

  /* 1.6.0 问题1：服务端 limit 夹取上限（server.py /api/perf/requests 夹
     5000）——窗口重载超上限必须分块；实际 cap 以服务端回显 limit 为准
     （自适应后端配置变化） */
  var REQ_LIMIT_MAX = 5000;

  /* 服务端排序参数（不带前导 "?"；未选排序时为空串——服务端默认
     start_ts desc） */
  function sortParams() {
    return state.sortKey
      ? "sort=" + encodeURIComponent(state.sortKey)
        + "&order=" + encodeURIComponent(state.sortOrder)
      : "";
  }

  /* 请求列表 URL 统一入口：limit/offset + 筛选 + 排序。loadRequests /
     loadRequestsLoaded / CSV 导出同走此处，杜绝"某条路径丢排序参数" */
  function requestsQuery(offset, limit) {
    var parts = ["limit=" + limit, "offset=" + offset];
    var qs = filterQuery(sortParams());
    if (qs) parts.push(qs);
    return "/api/perf/requests?" + parts.join("&");
  }

  /* 1.6.0 RC二节：统一请求身份——优先稳定数据库主键 id（perf_requests
     INTEGER PRIMARY KEY；服务端分页已有 id 次级排序）；无主键时按
     server_id+instance_id+request_id 复合身份（兼容回退）；缺 request_id
     回退旧 reqKey 组合。两实例同 request_id 不再被合并——列表去重/详情
     展开/滚动锚点/分页/自动刷新共用此身份。 */
  function reqIdentity(r) {
    if (!r) return "";
    if (r.id !== null && r.id !== undefined) return "id:" + r.id;
    if (r.request_id !== null && r.request_id !== undefined && r.request_id !== "") {
      /* 旧数据（check_frontend stub / 旧快照）可能缺 server_id/instance_id——
         缺失部分直接省略，不拼 "undefined"（保持旧 reqKey 语义兼容） */
      var parts = [];
      if (r.server_id !== null && r.server_id !== undefined) parts.push(String(r.server_id));
      if (r.instance_id !== null && r.instance_id !== undefined) parts.push(String(r.instance_id));
      parts.push(String(r.request_id));
      return parts.join("\x1f");
    }
    return String(r.start_ts) + ":" + String(r.profile_id) + ":" + String(r.output_tokens);
  }

  /* 按统一身份去重保序——连续插入下分页的兜底：新请求插入使旧页
     后移，相邻页重叠在此去重；offset 以结果长度重建，维持
     offset==requests.length 不变量 */
  function dedupeById(rows) {
    var seen = Object.create(null), out = [];
    for (var i = 0; i < rows.length; i++) {
      var key = reqIdentity(rows[i]);
      if (key !== "") {
        if (seen[key]) continue;
        seen[key] = 1;
      }
      out.push(rows[i]);
    }
    return out;
  }

  function loadRequests(reset) {
    /* 1.6.0 RC二节②：moreLoading 所有权——加载更多链由自身 moreSeq 代次
       复位。旧实现挂在 reqSeq 上：加载更多期间 refreshAuto/重置 bump
       reqSeq，迟到响应 token!==reqSeq 跳过复位 → moreLoading 永久卡死
       → 加载更多按钮失灵。代次只在通过护栏后占用（在途页双击不占代）。 */
    if (reset) { state.offset = 0; state.requests = []; state.moreLoading = false; }
    /* 1.6 #8：load-more 并发护栏——在途页重复点击直接忽略；reqSeq 丢弃
       过期响应（如筛选变化触发重置后仍在途的旧页） */
    if (!reset && state.moreLoading) return Promise.resolve();
    var mtoken = ++state.moreSeq;
    var token = ++state.reqSeq;
    if (!reset) state.moreLoading = true;
    /* 1.6.0 问题1：URL 形态统一走 requestsQuery（与 loadRequestsLoaded /
       CSV 导出同入口）；1.6 阶段二服务端排序口径不变（db 层 id 次级
       排序保证分页稳定） */
    var url = requestsQuery(state.offset, state.limit);
    return LM.api.get(url).then(function (data) {
      if (token !== state.reqSeq) return;
      state.total = (data && data.total) || 0;
      var rows = (data && data.requests) || [];
      /* 1.6.0 问题1：合并前按 request_id 去重——新请求在相邻页之间插入
         使旧页后移产生重叠，旧实现直接 concat 会留重复行 */
      if (reset) state.requests = dedupeById(rows);
      else state.requests = dedupeById(state.requests.concat(rows));
      /* 1.6.0 问题1：offset 以"已加载行数"重建（不变量
         offset==requests.length）。1.6 #8 历史：旧版累加 requests.length
         → 序列 0,200,600,1100 跳页又重复；改按本页行数推进（reset 分支
         同样推进，否则首次「加载更多」重复 offset=0）。插入漂移下
         去重后净增行数 < 本页行数，+= 会多计 → 以 length 重建自愈
         （失败不推进，下次点击重试同一页） */
      state.offset = state.requests.length;
      markOk("requests");
    }).catch(function () {
      if (token !== state.reqSeq) return;
      /* 1.6 风险2：reset 失败仍清空（offset 不变量优先），但标记失败域供提示条 */
      if (reset) { state.requests = []; state.total = 0; }
      markFailed("requests");
    }).then(function () {
      /* 1.6.0 RC二节②：moreLoading 按 moreSeq 代次复位——与 reqSeq（数据
         新鲜度）解耦，refreshAuto/重置抢跑不再卡死加载更多 */
      if (mtoken === state.moreSeq) state.moreLoading = false;
    });
  }

  /* 1.4.1：服务端全量统计（对比/报告/相关性的唯一口径；不受分页影响） */
  function loadStats() {
    /* 1.6 #9：基线档案随请求携带（baseline_id）——旧版只更新 state.baseline
       不发参数，基线选择从未生效；空 = 不传（后端按 1.4.2 语义回退） */
    var qs = filterQuery(state.baseline ? "baseline_id=" + encodeURIComponent(state.baseline) : "");
    /* 1.6 风险2：序号丢弃过期响应——筛选切换后在途的旧参数响应不再覆盖新值 */
    var token = ++state.statsSeq;
    return LM.api.get("/api/perf/stats" + (qs ? "?" + qs : "")).then(function (data) {
      if (token !== state.statsSeq) return;
      state.stats = (data && data.stats) || null;
      state.truncated = !!(data && data.truncated);
      state.baselineStats = (data && data.baseline) || null;
      state.statsServerId = (data && data.server_id) != null ? data.server_id : null; // §12-R2（§4）：报告"服务来源"
      state.lastGoodFilterKey = filterKey();
      state.lastGoodStats = state.stats;
      state.lastGoodTruncated = state.truncated;
      state.lastGoodBaselineStats = state.baselineStats;
      markOk("stats");
    }).catch(function () {
      if (token !== state.statsSeq) return;
      if (state.lastGoodFilterKey === filterKey() && state.lastGoodStats) {
        /* 1.6 风险2：同筛选失败保留上次成功值（stale 优于空白） */
        state.stats = state.lastGoodStats;
        state.truncated = state.lastGoodTruncated;
        state.baselineStats = state.lastGoodBaselineStats;
      } else {
        /* 筛选已切换（旧值不属于当前筛选）→ 清空，不展示错筛选数据 */
        state.stats = null;
        state.truncated = false;
        state.baselineStats = null;
      }
      markFailed("stats");
    });
  }

  /* 硬件与能效：近 24h 遥测序列（非 Strata 后端 404 → 静默为空） */
  function loadHardware() {
    return LM.api.get("/api/strata/hardware-trend?minutes=1440").then(function (data) {
      state.hardware = (data && data.series) || [];
      markOk("hardware");
    }).catch(function (err) {
      if (err && err.status === 404) {
        /* 非 Strata 后端：404 是预期"无能力"，不算失败——静默为空 */
        state.hardware = [];
        return;
      }
      /* 1.6 风险2：网络/5xx 失败保留上次成功序列 */
      markFailed("hardware");
    });
  }

  /* 1.4.2：配置变更时间线（只观测不推断）。
     1.6 阶段一·修复6：按当前筛选窗口（start/end）查询 + limit 5000；后端另
     返回 baseline（窗口起点前最后一条配置事件）——时间线首段=窗口起点的既有
     配置而非"未知"。失败保留旧时间线。 */
  function loadEvents() {
    var b = bounds();
    var qs = "limit=5000";
    if (b.start !== null) qs += "&start=" + b.start;
    if (b.end !== null) qs += "&end=" + b.end;
    /* 1.6.0 验收③：代次守卫——复现「7 天请求发出后切 30 天，30d 先回、
       7d 后回 → 界面选中 30 天但配置时间线被 7 天数据覆盖」。与 reqSeq/
       statsSeq 同模式：过期响应与过期失败都不落地（新代次接管渲染）。
       loadConfigs/loadHardware 与范围无关（无范围参数）无需守卫。 */
    var token = ++state.eventsSeq;
    return LM.api.get("/api/perf/config-events?" + qs).then(function (data) {
      if (token !== state.eventsSeq) return;
      state.events = (data && data.events) || [];
      state.eventsBaseline = (data && data.baseline) || null;
      markOk("events");
    }).catch(function () {
      if (token !== state.eventsSeq) return;
      /* 1.6 风险2：失败保留旧时间线（无筛选依赖，恒可保留） */
      markFailed("events");
    });
  }

  function refresh() {
    /* 1.6.0 RC二节③：用户操作不再被 state.loading 吞掉——复现「首次加载
       7 天期间切 30 天，界面选中 30 天但数据仍是 7 天」：最新选择必须
       最终生效。并发刷新安全性：reqSeq/statsSeq 代次守卫保证只有最新
       响应落地；loading 改计数（指示与 refreshAuto 护栏用）。 */
    state.loading = (state.loading || 0) + 1;
    state.cycleOk = 0; // 1.6 风险2：本轮成功域计数重置
    /* 1.6 #7：无能力时只探测 configs（自愈：切回 Strata 后能力恢复，
       全量刷新自动回来） */
    var jobs = state.unsupported ? [loadConfigs()]
      : [loadConfigs(), loadRequests(true), loadStats(), loadHardware(), loadEvents()];
    return Promise.all(jobs).then(function () {
      state.loading = Math.max(0, state.loading - 1);
      renderCycle();
    }, function () {
      state.loading = Math.max(0, state.loading - 1);
      renderCycle();
    });
  }

  /* 1.5.0 B4：自动刷新（app.js "perfAuto" poller，12s，仅性能页前台）——
     与手动 refresh()（重置分页）不同：筛选/分页/对比/编辑状态全部保留。
     请求列表按「已加载窗口」原位重载（[0, offset+limit) 全量替换，非清空
     非追加）；行内编辑进行中（state.editing）跳过整轮，防止重渲染清掉
     未保存输入；单域失败保留旧数据（stale 优于空白）。 */
  function refreshAuto() {
    if (state.loading || state.editing) return Promise.resolve();
    state.loading = (state.loading || 0) + 1;   // 1.6.0 RC二节③：计数制（与 refresh 并发兼容）
    state.cycleOk = 0; // 1.6 风险2
    var jobs = state.unsupported ? [loadConfigs()]  // 1.6 #7：无能力只探测
      : [loadConfigs(), loadRequestsLoaded(), loadStats(), loadHardware(), loadEvents()];
    return Promise.all(jobs).then(function () {
      state.loading = Math.max(0, state.loading - 1);
      renderCycle();
    }, function () {
      state.loading = Math.max(0, state.loading - 1);
      renderCycle();
    });
  }

  /* 1.6 风险2：轮末渲染策略——整轮全败（cycleOk=0 且有失败域）→ 只更新
     「刷新失败」提示条，不动其余 DOM（保住行内编辑/滚动位置/选中态）；
     部分或全部成功 → 正常 renderAll（失败域展示同筛选上次成功值） */
  function renderCycle() {
    if (state.cycleOk === 0 && Object.keys(state.failedDomains).length) {
      renderStaleNote();
      return;
    }
    renderAll();
  }

  /* 已加载窗口原位重载：1.6 #8 后 offset 即"已加载行数"（不变量
     offset == requests.length），重载窗口 = [0, offset)；offset=0（首屏
     未成功）时退化为拉一页。失败保留旧数据。
     1.6.0 问题1 三处修复：①超服务端上限分块请求——旧实现单请求
     limit=5200 被夹 5000 → 只回 5000 条但 offset 仍 5200 → 下一页漏
     200 条；现按 cap 分块（实际 cap 以服务端回显 limit 为准），块间
     合并去重后 offset 以结果长度重建。②reqSeq 代次守卫——旧实现无
     守卫，迟到的窗口重载可覆盖更新的用户排序/筛选结果。③携带
     sortParams——旧实现丢排序 → 窗口重载把用户的服务端排序冲掉。 */
  function loadRequestsLoaded() {
    var want = state.offset || state.limit;
    var token = ++state.reqSeq;
    var chunks = [];
    var cap = REQ_LIMIT_MAX;
    function step(off) {
      if (token !== state.reqSeq) return Promise.resolve(undefined);
      var lim = Math.min(cap, want - off);
      return LM.api.get(requestsQuery(off, lim)).then(function (data) {
        if (token !== state.reqSeq) return undefined;
        if (data && data.limit && data.limit < lim) cap = Math.min(cap, data.limit);
        var rows = (data && data.requests) || [];
        state.total = (data && data.total) || 0;
        chunks.push(rows);
        return rows.length >= lim ? off + rows.length : -1;  // -1 = 数据耗尽
      });
    }
    function loop(off) {
      return step(off).then(function (next) {
        if (token !== state.reqSeq || next === undefined || next < 0
            || next >= want) return;
        return loop(next);
      });
    }
    return loop(0).then(function () {
      if (token !== state.reqSeq) return;
      var merged = [];
      for (var i = 0; i < chunks.length; i++) {
        merged = merged.concat(chunks[i]);
      }
      state.requests = dedupeById(merged);
      state.offset = state.requests.length;
      markOk("requests");
    }).catch(function () {
      if (token !== state.reqSeq) return;
      /* 保留旧数据（1.6 风险2：同时标记失败域供提示条） */
      markFailed("requests");
    });
  }

  /* ---------- 渲染：配置档案 ---------- */

  function cfgSummary(cfg) {
    var keys = ["spec", "kv", "context", "drafting"];
    var parts = [];
    keys.forEach(function (k) {
      var v = cfg[k];
      if (v !== null && v !== undefined && v !== "") parts.push(k + "=" + v);
    });
    return parts.join(" · ") || "—";
  }

  /* 1.6 阶段二：配置管理表格（替代双列卡片）——A/B 选择 + 行点击详情 + 内联编辑。
     A=基准、B=对比（state.compare[0]=A、[1]=B，与 renderCompare 的 a/b 一致）。 */
  function renderConfigs() {
    var box = $("perfConfigs");
    if (!box) return;
    if (!state.configs.length) {
      box.innerHTML = '<div class="stat-hint">暂无配置档案——采集到 Strata /metrics 后自动生成。</div>';
      renderCfgDetail();
      return;
    }
    var aId = state.compare.length > 0 ? state.compare[0] : null;
    var bId = state.compare.length > 1 ? state.compare[1] : null;
    var rows = "";
    state.configs.forEach(function (c, i) {
      var cfg = c.config || {};
      var editing = state.editing && state.editing.id === c.id
        ? state.editing.field : null;
      var nameCell;
      if (editing) {
        nameCell = '<div class="perf-config-edit">'
          + '<input class="input small" type="text" data-edit-input="' + c.id + '"'
          + ' value="' + esc(editing === "name" ? (c.name || "") : (c.note || ""))
          + '" placeholder="' + (editing === "name" ? "档案名称（留空 = 自动编号）" : "备注（可留空）") + '">'
          + '<button class="btn primary small" data-edit-save="' + c.id + '" type="button">保存</button>'
          + '<button class="btn subtle small" data-edit-cancel="' + c.id + '" type="button">取消</button>'
          + "</div>";
      } else {
        nameCell = '<div class="perf-config-title">' + esc(c.name || ("档案 #" + (i + 1)))
          + ' <span class="perf-config-fp" title="指纹">' + esc(c.fingerprint) + "</span></div>";
      }
      rows += '<tr data-cfg-row="' + c.id + '"'
        + (state.detailId === c.id ? ' class="cfg-selected"' : "") + ">"
        + '<td data-label="选择">'
        /* 1.7 Iris：A=绿（基准）/ B=蓝（对比）——常驻类名驱动配色（pages.css .perf-ab-a/-b） */
        + '<button class="btn small perf-ab perf-ab-a' + (c.id === aId ? " perf-ab-on" : "") + '" data-cmp-a="' + c.id + '" type="button" title="设为基准 A（绿）">A</button> '
        + '<button class="btn small perf-ab perf-ab-b' + (c.id === bId ? " perf-ab-on" : "") + '" data-cmp-b="' + c.id + '" type="button" title="设为对比 B（蓝）">B</button></td>'
        + '<td class="al" data-label="名称">' + nameCell + "</td>"
        + '<td class="al" data-label="备注">' + esc(c.note || "—") + "</td>"
        + '<td class="al" data-label="模型">' + esc(cfg.model || "—") + "</td>"
        + '<td class="al" data-label="参数摘要">' + esc(cfgSummary(cfg)) + "</td>"
        + '<td class="al" data-label="生效窗口">' + fmtTs(c.first_seen) + " → " + fmtTs(c.last_seen) + "</td>"
        + '<td data-label="操作"><button class="btn subtle small" data-edit-name="' + c.id + '" type="button">名称</button> '
        + '<button class="btn subtle small" data-edit-note="' + c.id + '" type="button">备注</button></td>'
        + "</tr>";
    });
    box.innerHTML = '<table class="table-full table-perf-cfg"><thead><tr>'
      + '<th>选择</th><th class="al">名称</th><th class="al">备注</th><th class="al">模型</th>'
      + '<th class="al">参数摘要</th><th class="al">生效窗口</th><th>操作</th>'
      + '</tr></thead><tbody>' + rows + "</tbody></table>";
    // A/B 槽位分配：同槽再点取消；从另一槽移入；A/B 各一槽天然上限 2
    function assign(slot, id) {
      var at = state.compare.indexOf(id);
      if (at === slot) {
        state.compare.splice(at, 1);
      } else {
        if (at >= 0) state.compare.splice(at, 1);
        if (slot === 0) state.compare.unshift(id);
        else state.compare.push(id);
      }
      state.detailId = id;
      renderConfigs();
      renderCompare();
      renderCfgDetail();
    }
    box.querySelectorAll("[data-cmp-a]").forEach(function (b) {
      b.addEventListener("click", function (ev) {
        ev.stopPropagation();
        assign(0, Number(b.getAttribute("data-cmp-a")));
      });
    });
    box.querySelectorAll("[data-cmp-b]").forEach(function (b) {
      b.addEventListener("click", function (ev) {
        ev.stopPropagation();
        assign(1, Number(b.getAttribute("data-cmp-b")));
      });
    });
    // 行点击 -> 右侧详情面板
    box.querySelectorAll("tr[data-cfg-row]").forEach(function (tr) {
      tr.addEventListener("click", function () {
        state.detailId = Number(tr.getAttribute("data-cfg-row"));
        renderConfigs();
        renderCfgDetail();
      });
    });
    box.querySelectorAll("button[data-edit-name]").forEach(function (b) {
      b.addEventListener("click", function (ev) {
        ev.stopPropagation();
        startEdit(Number(b.getAttribute("data-edit-name")), "name");
      });
    });
    box.querySelectorAll("button[data-edit-note]").forEach(function (b) {
      b.addEventListener("click", function (ev) {
        ev.stopPropagation();
        startEdit(Number(b.getAttribute("data-edit-note")), "note");
      });
    });
    box.querySelectorAll("[data-edit-save]").forEach(function (b) {
      b.addEventListener("click", function (ev) {
        ev.stopPropagation();
        saveEdit(Number(b.getAttribute("data-edit-save")));
      });
    });
    box.querySelectorAll("[data-edit-cancel]").forEach(function (b) {
      b.addEventListener("click", function (ev) {
        ev.stopPropagation();
        state.editing = null;
        renderConfigs();
      });
    });
    box.querySelectorAll("[data-edit-input]").forEach(function (inp) {
      inp.addEventListener("click", function (ev) { ev.stopPropagation(); });
      inp.addEventListener("keydown", function (ev) {
        if (ev.key === "Enter") saveEdit(Number(inp.getAttribute("data-edit-input")));
        if (ev.key === "Escape") { state.editing = null; renderConfigs(); }
      });
      setTimeout(function () { inp.focus(); inp.select(); }, 0);
    });
    renderCfgDetail();
  }

  /* 1.6 阶段二：右侧详情面板——选中档案的完整参数 + 指纹复制 + 窗口内统计。
     指纹复制按钮走 bind() 里 #perfCfgDetail 的委托（与对比容器同模式）。 */
  function renderCfgDetail() {
    var box = $("perfCfgDetail");
    if (!box) return;
    var c = null;
    state.configs.forEach(function (x) { if (x.id === state.detailId) c = x; });
    if (!c) {
      box.innerHTML = '<div class="stat-hint">点击左侧档案行查看完整参数与窗口内统计。</div>';
      return;
    }
    var cfg = c.config || {};
    var p = profileStat(c.id);
    var html = '<div class="perf-subhead">' + esc(c.name || ("档案 #" + c.id)) + "</div>"
      + '<div class="cmp-fp"><code>' + esc(c.fingerprint || "—") + "</code>"
      + '<button class="btn subtle small" data-copy-fp="' + esc(c.fingerprint || "") + '" type="button">复制指纹</button></div>'
      + '<div class="perf-config-meta">' + esc(cfg.model || "—") + " · "
      + esc(c.engine_version || cfg.engine_version || "—") + "</div>"
      + '<table class="table-full table-perf-cfg-detail"><tbody>';
    CFG_LABELS.forEach(function (pair) {
      html += '<tr><td class="al" data-label="参数">' + esc(pair[1])
        + '</td><td class="al" data-label="值">' + esc(fmtCfgVal(cfg[pair[0]])) + "</td></tr>";
    });
    html += "</tbody></table>";
    if (p) {
      html += '<div class="perf-subhead">窗口内统计（' + esc(rangeLabel()) + "）</div>"
        + '<table class="table-full table-perf-cfg-detail"><tbody>'
        + '<tr><td class="al">样本数</td><td>' + esc(fmtNum(p.n)) + "</td></tr>"
        + '<tr><td class="al">Decode 中位</td><td>' + esc(fmtNum(p.decode_tok_s.median, 1) + " tok/s") + "</td></tr>"
        + '<tr><td class="al">首 Token P95</td><td>' + esc(fmtNum(p.first_token_s.p95, 2) + " s") + "</td></tr>"
        + '<tr><td class="al">草稿接受率</td><td>' + esc(fmtPct(p.drafts.rate)) + "</td></tr>"
        + "</tbody></table>";
    }
    box.innerHTML = html;
  }

  function startEdit(id, field) {
    state.editing = { id: id, field: field };
    renderConfigs();
  }

  function saveEdit(id) {
    if (!state.editing || state.editing.id !== id) return;
    var field = state.editing.field;
    var inp = document.querySelector('[data-edit-input="' + id + '"]');
    var value = inp ? inp.value.trim() : "";
    var body = {};
    if (field === "name") body.name = value;
    else body.note = value;
    LM.api.put("/api/perf/configs/" + id + "/meta", body).then(function () {
      state.editing = null;
      LM.ui.toast("已保存", "success");
      return loadConfigs();
    }).then(function () {
      renderAll();
    }).catch(function (e) {
      LM.ui.toast("保存失败：" + ((e && e.message) || e), "error");
    });
  }

  /* ---------- 渲染：对比（参数 + 性能，1.4.1） ---------- */

  function profileStat(pid) {
    var list = (state.stats && state.stats.profiles) || [];
    for (var i = 0; i < list.length; i++) {
      var p = list[i];
      if (pid === null || pid === undefined) {
        if (p.profile_id === null || p.profile_id === undefined) return p;
      } else if (Number(p.profile_id) === Number(pid)) return p;
    }
    return null;
  }

  function deltaPct(va, vb) {
    var a = Number(va), b = Number(vb);
    if (!isFinite(a) || !isFinite(b) || a === 0) return "—";
    var d = (b - a) / Math.abs(a) * 100;
    return (d >= 0 ? "+" : "") + d.toFixed(1) + "%";
  }

  /* 1.7：参数差异展示优先级——上下文/KV 与投机参数在前，其余按 CFG_LABELS 顺序 */
  var CMP_PRIORITY = ["context", "kv", "kv_resident", "spec", "mtp_max", "spec_min_p", "drafting", "lookup"];
  function cmpRank(key) {
    var at = CMP_PRIORITY.indexOf(key);
    return at < 0 ? CMP_PRIORITY.length + 1 : at;
  }

  /* 1.7：指标方向语义——"up"=越高越好、"down"=越低越好、null=中性（不判改善/退化） */
  var METRIC_DIR = {
    "样本数": null,
    "Decode 均值 tok/s": "up",
    "Decode 中位 tok/s": "up",
    "Decode P95 tok/s": "up",
    "首 Token 均值 s": "down",
    "首 Token P95 s": "down",
    "排队均值 s": "down",
    "草稿接受率（加权）": "up",
    "草稿覆盖率": "up",
    /* 1.7 Iris：缓存命中（实测）与 KV 容量（配置）分离——
       缓存读取率 = 前缀缓存命中的 prompt token 占比；专家命中率 = MoE 专家缓存命中 */
    "专家命中率": "up",
    "输出 Token": null,
    "缓存读取率": "up",
  };
  /* 率类指标 Δ 用百分点（pp），其余用相对 % */
  var METRIC_PP = { "草稿接受率（加权）": 1, "草稿覆盖率": 1, "专家命中率": 1, "缓存读取率": 1 };
  function ppVal(label, p) {
    switch (label) {
      case "草稿接受率（加权）": return p.drafts.rate;
      case "草稿覆盖率": return p.drafts.coverage;
      case "专家命中率": return p.hit_rate.mean;
      case "缓存读取率": return p.cache_reuse_rate;
      default: return null;
    }
  }
  /* 1.6 阶段六：差异方向色——改善=success/退化=error/持平与中性=secondary
     （任务书：对比结果含差异方向色）。返回受控 HTML（无用户数据），调用方不得再 esc。 */
  function deltaMark(d, dir, isPp) {
    var txt = (d >= 0 ? "+" : "") + d.toFixed(1) + (isPp ? " pp" : "%");
    if (!dir || Math.abs(d) < 0.05) return '<span class="delta-flat">' + txt + " 持平</span>";
    var better = dir === "up" ? d > 0 : d < 0;
    return '<span class="' + (better ? "delta-better" : "delta-worse") + '">' + txt
      + (better ? " ↑改善" : " ↓退化") + "</span>";
  }
  function deltaCell(label, pa, pb) {
    if (!pa || !pb || label === "样本数") return "—";
    if (METRIC_PP[label]) {
      var va = ppVal(label, pa), vb = ppVal(label, pb);
      if (va === null || va === undefined || vb === null || vb === undefined) return "—";
      return deltaMark((vb - va) * 100, METRIC_DIR[label], true);
    }
    var m = /([+-]?[\d.]+)\s*%/.exec(deltaOf(label, pa, pb));
    if (!m) return "—";
    return deltaMark(Number(m[1]), METRIC_DIR[label], false);
  }

  function renderCompare() {
    var sec = $("perfCompareSection");
    var wrap = $("perfCompareWrap");
    var meta = $("perfCompareMeta");
    if (!sec || !wrap) return;
    // 1.7：节常驻可见——未选满两份时给出「如何开始对比」引导（而非整节隐藏）
    sec.hidden = false;
    if (state.compare.length !== 2) {
      if (meta) meta.textContent = "";
      wrap.innerHTML = '<div class="stat-hint">勾选上方任意两份配置档案即可开始对比——'
        + "优先展示上下文 / KV / 投机参数差异，并附同窗性能对比、样本量与可比性提示。</div>";
      return;
    }
    var a = null, b = null;
    state.configs.forEach(function (c) {
      if (c.id === state.compare[0]) a = c;
      if (c.id === state.compare[1]) b = c;
    });
    if (!a || !b) {
      if (meta) meta.textContent = "";
      wrap.innerHTML = '<div class="stat-hint">所选档案已不在列表中，请重新勾选两份档案。</div>';
      return;
    }
    if (meta) {
      // 1.7：首行展示名称或模型（任务书：对比首行展示名称/模型）；
      // 1.7 Iris：A=绿 B=蓝 标签（与配置页 A/B 按钮同色）
      var na = a.name || (a.config && a.config.model) || ("#" + a.id);
      var nb = b.name || (b.config && b.config.model) || ("#" + b.id);
      meta.innerHTML = '<span class="cmp-ab-tag cmp-a-tag">A</span> ' + esc(na)
        + ' <span class="cmp-vs">vs</span> '
        + '<span class="cmp-ab-tag cmp-b-tag">B</span> ' + esc(nb);
    }
    var ca = a.config || {}, cb = b.config || {};
    /* 参数差异：按优先级排序（上下文 / KV / 投机参数在前） */
    var diffRows = [];
    var diffs = 0;
    CFG_LABELS.forEach(function (pair) {
      var k = pair[0];
      var sa = fmtCfgVal(ca[k]), sb = fmtCfgVal(cb[k]);
      if (sa === sb) return;
      diffs++;
      diffRows.push({ rank: cmpRank(k), html: '<tr><td class="al" data-label="参数">' + esc(pair[1])
        + '</td><td class="al" data-label="A">' + esc(sa) + '</td><td class="al" data-label="B">' + esc(sb) + "</td></tr>" });
    });
    diffRows.sort(function (x, y) { return x.rank - y.rank; });
    var rows = diffRows.map(function (r) { return r.html; }).join("");
    var html =
      '<div class="perf-subhead">参数差异</div>'
      + '<table class="table-full table-perf-cmp"><thead><tr><th class="al">参数</th><th class="al cmp-col-a">A</th><th class="al cmp-col-b">B</th></tr></thead><tbody>'
      + (rows || '<tr><td colspan="3">两份档案参数完全一致</td></tr>')
      + "</tbody></table>"
      + '<div class="stat-hint">差异参数 ' + diffs + " 项（仅列出值不同者；上下文 / KV / 投机参数优先展示）。</div>";

    /* 性能对比：4 列（指标/A/B/变化），方向语义 + 样本量（任务书）
       1.7 Iris：分组行（基础/速度/延迟/缓存命中/推测解码）+ KV 容量（配置值）独立组——
       缓存命中（实测读取率）与 KV 容量（配置容量）分离展示；A 列绿 / B 列蓝 */
    var pa = profileStat(a.id), pb = profileStat(b.id);
    html += '<div class="perf-subhead">性能对比（' + esc(rangeLabel()) + "）</div>";
    if (!pa && !pb) {
      html += '<div class="stat-hint">当前筛选范围内无请求数据，无法对比性能（下方 KV 容量对比仍有效）。</div>';
    }
    var groups = [
      { name: "基础", rows: [
        ["样本数", function (p) { return p ? fmtNum(p.n) : "—"; }],
        ["输出 Token", function (p) { return p ? fmtNum(p.tokens.output) : "—"; }],
      ] },
      { name: "速度", rows: [
        ["Decode 均值 tok/s", function (p) { return p ? fmtNum(p.decode_tok_s.mean, 1) : "—"; }],
        ["Decode 中位 tok/s", function (p) { return p ? fmtNum(p.decode_tok_s.median, 1) : "—"; }],
        ["Decode P95 tok/s", function (p) { return p ? fmtNum(p.decode_tok_s.p95, 1) : "—"; }],
      ] },
      { name: "延迟", rows: [
        ["首 Token 均值 s", function (p) { return p ? fmtNum(p.first_token_s.mean, 2) : "—"; }],
        ["首 Token P95 s", function (p) { return p ? fmtNum(p.first_token_s.p95, 2) : "—"; }],
        ["排队均值 s", function (p) { return p ? fmtNum(p.queue_s.mean, 2) : "—"; }],
      ] },
      { name: "缓存命中（实测）", rows: [
        /* 缓存读取率 = 前缀缓存读取的 prompt token 占比（Σcached/(Σcached+Σprompt_new)）
           ——缓存命中模型必须显示该项（Iris 任务书） */
        ["缓存读取率", function (p) { return p ? fmtPct(p.cache_reuse_rate) : "—"; }],
        ["专家命中率", function (p) { return p ? fmtPct(p.hit_rate.mean) : "—"; }],
      ] },
      { name: "推测解码", rows: [
        ["草稿接受率（加权）", function (p) { return p ? fmtPct(p.drafts.rate) : "—"; }],
        ["草稿覆盖率", function (p) { return p ? fmtPct(p.drafts.coverage) : "—"; }],
      ] },
    ];
    var rows2 = "";
    if (pa || pb) {
      groups.forEach(function (g) {
        rows2 += '<tr class="cmp-group-row"><td colspan="4">' + esc(g.name) + "</td></tr>";
        g.rows.forEach(function (m) {
          var sa = m[1](pa), sb = m[1](pb);
          rows2 += '<tr><td class="al" data-label="指标">' + esc(m[0]) + '</td><td data-label="A">' + esc(sa)
            + '</td><td data-label="B">' + esc(sb) + '</td><td data-label="变化">' + deltaCell(m[0], pa, pb) + "</td></tr>";
        });
      });
    }
    /* KV 容量组：配置值（非实测字节数——后端未提供 per-profile KV 字节大小），
       独立于请求数据、恒可对比；变化列 "—" */
    rows2 += '<tr class="cmp-group-row"><td colspan="4">KV 容量（配置值）</td></tr>';
    [
      ["KV 缓存类型", fmtCfgVal(ca.kv), fmtCfgVal(cb.kv)],
      ["KV 常驻 Token", fmtCfgVal(ca.kv_resident), fmtCfgVal(cb.kv_resident)],
      ["会话缓存 MiB", fmtCfgVal(ca.conversation_cache_mib), fmtCfgVal(cb.conversation_cache_mib)],
      ["会话缓存槽位", fmtCfgVal(ca.conversation_cache_slots), fmtCfgVal(cb.conversation_cache_slots)],
      ["专家缓存 MiB", fmtCfgVal(ca.expert_cache_mib), fmtCfgVal(cb.expert_cache_mib)],
    ].forEach(function (r) {
      rows2 += '<tr><td class="al" data-label="指标">' + esc(r[0]) + '</td><td data-label="A">'
        + esc(r[1]) + '</td><td data-label="B">' + esc(r[2]) + '</td><td data-label="变化">—</td></tr>';
    });
    html += '<table class="table-full table-perf-cmp"><thead><tr><th class="al">指标</th><th class="cmp-col-a">A</th><th class="cmp-col-b">B</th><th>变化（B vs A）</th></tr></thead><tbody>'
      + rows2 + "</tbody></table>";
    // 1.7：样本量说明（任务书：对比必须展示样本量）+ 缓存/KV 口径说明
    if (pa || pb) {
      html += '<div class="stat-hint">样本量：A n=' + (pa ? pa.n : 0) + " · B n=" + (pb ? pb.n : 0)
        + "（服务端全量聚合，与当前筛选同口径；n&lt;5 仅供参考）。</div>";
    }
    html += '<div class="stat-hint">缓存读取率 = 前缀缓存读取的 prompt token 占比（实测）；KV 容量为配置值'
      + "（后端未提供 per-profile KV 字节大小），两者口径不同，分开列示。</div>";

    /* 可比性提示（任务书 §4：样本不足或条件不可比时明确提示） */
    var notes = [];
    if (pa && pb) {
      if ((pa.n || 0) < 5 || (pb.n || 0) < 5) {
        notes.push("样本数不足（<5），性能对比仅供参考。");
      }
      if ((ca.model || "—") !== (cb.model || "—")) {
        notes.push("两份档案模型不同（" + (ca.model || "—") + " / " + (cb.model || "—")
          + "），性能差异不完全由参数导致。");
      }
      var ea = a.engine_version || ca.engine_version || "—";
      var eb = b.engine_version || cb.engine_version || "—";
      if (ea !== eb) {
        notes.push("引擎版本不同（" + ea + " / " + eb + "），性能差异可能来自引擎升级。");
      }
      // 1.7：上下文长度与缓存分布差异（任务书：可比性提示）
      if (fmtCfgVal(ca.context) !== fmtCfgVal(cb.context)) {
        notes.push("上下文窗口不同（" + fmtCfgVal(ca.context) + " / " + fmtCfgVal(cb.context)
          + "），KV 占用与 prefill 规模不可直接比较。");
      }
      var kra = pa.cache_reuse_rate, krb = pb.cache_reuse_rate;
      if (kra !== null && kra !== undefined && krb !== null && krb !== undefined
        && Math.abs(kra - krb) > 0.2) {
        notes.push("缓存读取分布不同（A " + fmtPct(kra) + " / B " + fmtPct(krb)
          + "），Decode / Prefill 速度受前缀缓存命中率影响。");
      }
    }
    notes.push("相关不等于因果：两个窗口的负载、上下文长度与并发可能不同；"
      + "参数对比未控制变量，结论请结合实际压测验证。");
    html += notes.map(function (t) { return '<div class="stat-hint">⚠ ' + esc(t) + "</div>"; }).join("");

    /* 1.7：完整指纹与原始配置——默认折叠，指纹可复制（任务书：对比视图含完整指纹与原始配置） */
    html += '<details class="cmp-details"><summary>完整指纹与原始配置</summary>';
    [["A", a], ["B", b]].forEach(function (pair2) {
      var tag = pair2[0], c = pair2[1];
      var cfg2 = c.config || {};
      html += '<div class="perf-subhead">' + tag + "：" + esc(c.name || ("#" + c.id)) + "</div>";
      html += '<div class="cmp-fp"><code>' + esc(c.fingerprint || "—") + "</code>"
        + '<button class="btn subtle small" data-copy-fp="' + esc(c.fingerprint || "") + '" type="button">复制指纹</button></div>';
      html += '<table class="table-full table-perf-cmp"><thead><tr><th class="al">参数</th><th class="al">值</th></tr></thead><tbody>';
      CFG_LABELS.forEach(function (p2) {
        html += '<tr><td class="al" data-label="参数">' + esc(p2[1]) + '</td><td class="al" data-label="值">'
          + esc(fmtCfgVal(cfg2[p2[0]])) + "</td></tr>";
      });
      html += "</tbody></table>";
    });
    html += "</details>";
    wrap.innerHTML = html;
  }

  /* Δ% 取值：与 renderCompare 的 metrics 行一一对应（避免重复闭包） */
  function deltaOf(label, pa, pb) {
    function pick(p) {
      switch (label) {
        case "Decode 均值 tok/s": return p.decode_tok_s.mean;
        case "Decode 中位 tok/s": return p.decode_tok_s.median;
        case "Decode P95 tok/s": return p.decode_tok_s.p95;
        case "首 Token 均值 s": return p.first_token_s.mean;
        case "首 Token P95 s": return p.first_token_s.p95;
        case "排队均值 s": return p.queue_s.mean;
        case "草稿接受率（加权）": return p.drafts.rate;
        case "草稿覆盖率": return p.drafts.coverage;
        case "专家命中率": return p.hit_rate.mean;
        case "输出 Token": return p.tokens.output;
        case "缓存读取率": return p.cache_reuse_rate;
        default: return null;
      }
    }
    return deltaPct(pick(pa), pick(pb));
  }

  function fmtCfgVal(v) {
    if (v === null || v === undefined) return "—";
    if (Array.isArray(v)) return v.join(", ") || "—";
    if (typeof v === "number") return fmtNum(v);
    return String(v);
  }

  /* ---------- 渲染：请求历史 ---------- */

  function profileName(id) {
    if (id === null || id === undefined) return "未知配置";
    var name = null;
    state.configs.forEach(function (c) { if (c.id === id) name = c.name || ("#" + c.id); });
    return name || ("#" + id);
  }

  /* 1.7：请求行展开——默认 7 列（时间/配置/输入/输出/生成速度/首Token延迟/结束原因），
     点击时间列按钮展开明细行（新输入/缓存/排队/Draft/专家命中/推理恢复/时长） */
  function reqKey(r) {
    /* 1.6.0 RC二节：统一身份（DB 主键 id 优先）——旧实现只按 request_id，
       两实例同 request_id 时键碰撞：明细行同时展开收起、滚动锚点落错行 */
    return reqIdentity(r);
  }
  function toggleReq(key) {
    if (state.expandedReqs[key]) delete state.expandedReqs[key];
    else state.expandedReqs[key] = true;
    renderRequests();
  }
  function reqDetailRow(r) {
    var cells = [
      ["新输入", fmtNum(r.prompt_new)],
      ["缓存复用", fmtNum(r.cached_tokens) + (r.prompt_tokens ? "（" + fmtPct(r.cached_tokens / r.prompt_tokens) + "）" : "")],
      ["排队", r.queue_s === null || r.queue_s === undefined ? "—" : Number(r.queue_s).toFixed(2) + " s"],
      ["时长", fmtDur(r.duration_s)],
      ["Draft 数", r.drafts_offered ? fmtNum(r.drafts_offered) + "（接受 " + fmtPct(r.drafts_accepted / r.drafts_offered) + "）" : "—"],
      ["专家命中", fmtPct(r.hit_rate)],
      ["推理恢复", reasoningCell(r)],
    ];
    return '<tr class="perf-req-detail"><td colspan="7"><div class="perf-req-detail-grid">'
      + cells.map(function (c) {
          return '<div class="prd-cell"><span class="prd-label">' + esc(c[0]) + '</span><span class="prd-value">' + esc(c[1]) + "</span></div>";
        }).join("")
      + "</div></td></tr>";
  }

  function renderRequests() {
    var wrap = $("perfRequestsWrap");
    var hint = $("perfRequestsHint");
    var more = $("perfMoreBtn");
    if (!wrap) return;
    if (!state.requests.length) {
      wrap.innerHTML = "";
      if (hint) hint.textContent = state.total
        ? "当前筛选无记录。"
        : "暂无请求历史——请求完成后约 2s 内落库（保留期见 perf.retention_days）。";
      if (more) more.hidden = true;
      return;
    }
    var rows = "";
    state.requests.forEach(function (r) {
      var key = reqKey(r);
      var open = !!state.expandedReqs[key];
      rows += '<tr data-req-key="' + esc(key) + '">'
        + '<td class="al"><button class="perf-req-exp" data-req-toggle="' + esc(key) + '" type="button" aria-label="' + (open ? "收起明细" : "展开明细") + '">' + (open ? "▾" : "▸") + "</button>" + esc(fmtTs(r.start_ts)) + "</td>"
        + '<td class="al">' + esc(profileName(r.profile_id)) + "</td>"
        + "<td>" + esc(fmtNum(r.prompt_tokens)) + "</td>"
        + "<td>" + esc(fmtNum(r.output_tokens)) + "</td>"
        + "<td>" + esc(fmtNum(r.decode_tok_s, 1)) + "</td>"
        + "<td>" + esc(r.first_token_s === null || r.first_token_s === undefined ? "—" : Number(r.first_token_s).toFixed(2) + " s") + "</td>"
        + "<td>" + esc(r.finish || "—") + "</td>"
        + "</tr>";
      if (open) rows += reqDetailRow(r);
    });
    /* 1.6 阶段六：状态保持——重渲染前记录滚动锚点（首个可见行键+视口偏移），
       渲染后补偿 .content 滚动；自动刷新/加载更多不再把阅读位置跳回顶部。
       视图隐藏（offsetParent=null）时跳过。 */
    var anchorKey = null, anchorTop = null, scroller = null;
    if (wrap.offsetParent) {
      scroller = document.querySelector(".content");
      var visTop = (scroller ? scroller.getBoundingClientRect().top : 0) + 8;
      var trs = wrap.querySelectorAll("tr[data-req-key]");
      for (var ti = 0; ti < trs.length; ti++) {
        var r0 = trs[ti].getBoundingClientRect();
        if (r0.bottom > visTop) { anchorKey = trs[ti].getAttribute("data-req-key"); anchorTop = r0.top; break; }
      }
    }
    /* 1.6 阶段二：列头排序——服务端排序（完整筛选集口径）；▲/▼ 标注当前排序列。
       点击处理走 bind() 里 #perfRequestsWrap 的委托（innerHTML 重建不丢监听）。 */
    function th(label, key, cls) {
      var on = state.sortKey === key;
      var ind = on ? (state.sortOrder === "asc" ? " ▲" : " ▼") : "";
      return '<th class="' + (cls ? cls + " " : "") + 'perf-sort-th" data-sort="' + key
        + '" aria-sort="' + (on ? (state.sortOrder === "asc" ? "ascending" : "descending") : "none")
        + '" title="点击排序">' + esc(label) + ind + "</th>";
    }
    wrap.innerHTML =
      '<table class="table-full table-perf-req"><thead><tr>'
      + th("时间", "start_ts", "al") + '<th class="al">配置</th>'
      + th("输入", "prompt_tokens") + th("输出", "output_tokens")
      + th("生成速度 tok/s", "decode_tok_s") + th("首 Token 延迟", "first_token_s")
      + "<th>结束原因</th>"
      + "</tr></thead><tbody>" + rows + "</tbody></table>";
    if (anchorKey !== null && scroller) {
      var trNew = wrap.querySelector('tr[data-req-key="' + window.CSS.escape(anchorKey) + '"]');
      if (trNew) {
        var delta = trNew.getBoundingClientRect().top - anchorTop;
        if (Math.abs(delta) > 1) scroller.scrollTop += delta;
      }
    }
    if (hint) {
      hint.textContent = "共 " + state.total + " 条，已显示 " + state.requests.length + " 条。"
        + "（表格为分页展示；统计口径见下方报告，来自服务端全量聚合）";
    }
    if (more) more.hidden = state.requests.length >= state.total;
  }

  function renderProfileFilter() {
    var sel = $("perfProfileFilter");
    if (!sel) return;
    var cur = state.profileFilter;
    var html = '<option value="">全部配置</option>';
    state.configs.forEach(function (c) {
      html += '<option value="' + c.id + '">' + esc(c.name || ("档案 #" + c.id)) + "</option>";
    });
    sel.innerHTML = html;
    sel.value = cur;
    /* 1.4.2：基线选择（报告同窗对比用；与档案筛选独立） */
    var bl = $("perfBaselineFilter");
    if (bl) {
      var curB = state.baseline;
      var htmlB = '<option value="">不与基线对比</option>';
      state.configs.forEach(function (c) {
        htmlB += '<option value="' + c.id + '">基线：' + esc(c.name || ("档案 #" + c.id)) + "</option>";
      });
      bl.innerHTML = htmlB;
      bl.value = curB;
      if (bl.value !== curB) { state.baseline = ""; bl.value = ""; }
    }
  }

  /* 1.4.2 推理质量：恢复次数 + 重复覆盖率（引擎行为观测，非正确性判定；缺失不造 0） */
  function reasoningCell(r) {
    var rec = r.reasoning_recoveries, cov = r.reasoning_repeat_coverage;
    var hasRec = rec !== null && rec !== undefined && rec !== "";
    var hasCov = cov !== null && cov !== undefined && cov !== "";
    if (!hasRec && !hasCov) return "—";
    if (hasRec && !hasCov) return fmtNum(rec) + " 次恢复";
    if (!hasRec && hasCov) return "覆盖 " + fmtPct(cov);
    return fmtNum(rec) + " 次 / " + fmtPct(cov);
  }

  /* 1.4.2：配置变更时间线（startup/poll/reconnect/backfill 观测）。
     1.6 阶段一·修复6 窗口感知重写：
     - 首段=baseline（窗口起点既有配置；无 baseline 且有窗口内事件 -> "未知
       配置"虚线段，不假装知道窗口起点的配置状态）；
     - 窗口内连续同指纹事件合并为段；段宽 ∝ 时长；
     - 历史窗口（end 已过）末段不标"进行中"——事件已完整；
     - 颜色按指纹哈希稳定映射（同一配置恒同色——A→B→A 的两段 A 同色）；
     - 来源中文（启动/重连/轮询/回填）；时长按自然中文（秒/分钟/小时/天）。 */
  var SRC_ZH = { startup: "启动", reconnect: "重连", poll: "轮询", backfill: "回填" };

  function fpColor(fp) {
    var h = 0;
    for (var i = 0; i < fp.length; i++) h = (h * 31 + fp.charCodeAt(i)) >>> 0;
    return "phase-" + (h % 6);
  }

  function renderEvents() {
    var wrap = $("perfEventsWrap");
    var hint = $("perfEventsHint");
    if (!wrap) return;
    if (!state.events.length && !state.eventsBaseline) {
      wrap.innerHTML = "";
      if (hint) hint.textContent = "暂无配置变更记录——引擎配置指纹变化时自动记录。";
      return;
    }
    var b = bounds();
    var nowS = Date.now() / 1000;
    var winStart = (b.start !== null) ? b.start : null;
    var winEnd = (b.end !== null) ? b.end : nowS;
    var liveWindow = winEnd >= nowS - 30;   // 窗口 reaching 现在 -> 末段可标"进行中"
    var asc = (state.events || []).slice().reverse();  // ts 升序
    // 1) 构建阶段：baseline（或未知段）作起点 + 窗口内事件切段
    var phases = [];
    var base = state.eventsBaseline;
    if (winStart !== null) {
      if (base && base.fingerprint) {
        phases.push({ fp: String(base.fingerprint), start: winStart,
                      source: base.source, profileId: base.profile_id,
                      requests: base.request_count || 0, synthetic: true });
      } else if (asc.length) {
        // 窗口起点的配置状态未知（无历史事件）——单独标记，不假装知道
        phases.push({ fp: "", start: winStart, unknown: true });
      }
      asc.forEach(function (e) {
        if (e.ts < winStart || e.ts >= winEnd) return;
        var fp = String(e.fingerprint || "");
        var last = phases.length ? phases[phases.length - 1] : null;
        // baseline 与窗口内首事件同指纹 -> 并入首段（同色延续，不重复成段）
        if (last && last.fp === fp && !last.unknown) last.end = e.ts;
        else phases.push({ fp: fp, start: e.ts, source: e.source,
                           profileId: e.profile_id, requests: e.request_count || 0 });
      });
    } else {
      asc.forEach(function (e) {
        var fp = String(e.fingerprint || "");
        var last = phases.length ? phases[phases.length - 1] : null;
        if (last && last.fp === fp) last.end = e.ts;
        else phases.push({ fp: fp, start: e.ts, source: e.source,
                           profileId: e.profile_id, requests: e.request_count || 0 });
      });
    }
    var band = "";
    if (phases.length) {
      var letters = {}, order = 0;
      phases.forEach(function (p) {
        if (p.unknown) return;
        if (!(p.fp in letters)) letters[p.fp] = String.fromCharCode(65 + order++);
      });
      var segEnd = liveWindow ? nowS : winEnd;
      var totalSec = Math.max(1, segEnd - phases[0].start);
      var segs = "";
      phases.forEach(function (p, i) {
        var end = i + 1 < phases.length ? phases[i + 1].start : segEnd;
        var dur = Math.max(0, end - p.start);
        var grow = Math.max(3, Math.round(dur / totalSec * 100));
        var isLast = i + 1 >= phases.length;
        var L = p.unknown ? "?" : letters[p.fp];
        var cls = p.unknown ? "perf-phase-seg phase-unknown"
                            : "perf-phase-seg " + fpColor(p.fp);
        var tip = (p.unknown
          ? "未知配置 · " + fmtTs(p.start, true) + " 起 · 时长 " + fmtDur(dur)
          : L + " · 指纹 " + (p.fp ? p.fp.slice(0, 12) + "…" : "—") + " · "
            + fmtTs(p.start, true) + " 起 · 时长 " + fmtDur(dur)
            + (isLast && liveWindow ? " · 进行中" : ""))
          + (p.synthetic ? "（窗口起点既有配置）" : "")
          + " · 来源 " + (p.unknown ? "—" : (SRC_ZH[p.source] || p.source || "—"))
          + " · 档案 " + (p.profileId === null || p.profileId === undefined ? "—" : profileName(p.profileId))
          + " · 回填请求 " + fmtNum(p.requests || 0);
        segs += '<div class="' + cls + '" style="flex-grow:' + grow
          + '" title="' + esc(tip) + '"><span>' + esc(L) + "</span></div>";
      });
      var pattern = phases.map(function (p) { return p.unknown ? "?" : letters[p.fp]; }).join("→");
      band = '<div class="perf-phase-band-wrap"><div class="perf-phase-summary">配置阶段 '
        + phases.length + " 个 · 切换 " + Math.max(0, phases.length - 1) + " 次"
        + (phases.length <= 8 ? " · 模式 " + esc(pattern) : "") + "</div>"
        + '<div class="perf-phase-band" aria-hidden="true">' + segs + "</div></div>";
    }
    var rows = "";
    state.events.forEach(function (e) {
      rows += "<tr>"
        + '<td data-label="时间">' + esc(fmtTs(e.ts, true)) + "</td>"
        + '<td data-label="配置指纹"><code>' + esc(String(e.fingerprint || "").slice(0, 12)) + "…</code></td>"
        + '<td data-label="来源">' + esc(SRC_ZH[e.source] || e.source || "—") + "</td>"
        + '<td data-label="对应档案">' + esc(e.profile_id === null || e.profile_id === undefined ? "—" : profileName(e.profile_id)) + "</td>"
        + '<td data-label="回填请求数">' + esc(e.request_count === null || e.request_count === undefined ? "—" : fmtNum(e.request_count)) + "</td>"
        + "</tr>";
    });
    wrap.innerHTML = band
      + '<table class="table-full table-perf-tl"><thead><tr>'
      + "<th>时间</th><th>配置指纹</th><th>来源</th><th>对应档案</th><th>回填请求数</th>"
      + "</tr></thead><tbody>" + rows + "</tbody></table>";
    if (hint) {
      hint.textContent = "最多显示 5000 条（ts 倒序，随所选时间窗过滤）；时间线只记录指纹变化，不记录参数内容。";
    }
  }

  /* ---------- 报告（1.4.1 扩展：摘要/分桶/相关性/异常/硬件能效/调优参考） ---------- */

  function statOf(p, path) {
    // path 形如 "decode_tok_s.median"
    var cur = p;
    var parts = path.split(".");
    for (var i = 0; i < parts.length; i++) {
      if (cur === null || cur === undefined) return null;
      cur = cur[parts[i]];
    }
    return cur === undefined ? null : cur;
  }

  function corrStrength(r) {
    if (r === null || r === undefined) return "无法计算";
    var a = Math.abs(r);
    var s = a >= 0.7 ? "强" : a >= 0.4 ? "中等" : a >= 0.2 ? "弱" : "极弱";
    return s + (r >= 0 ? "正相关" : "负相关");
  }

  function hwStats() {
    var rows = state.hardware || [];
    var out = { power: null, vram: null, span: null };
    if (!rows.length) return out;
    var pw = [], vr = [];
    rows.forEach(function (r) {
      var p = Number(r.gpu_power), v = Number(r.gpu_mem_used);
      if (isFinite(p) && p > 0) pw.push(p);
      if (isFinite(v) && v >= 0) vr.push(v);
    });
    function agg(arr) {
      if (!arr.length) return null;
      var sum = 0, max = -Infinity;
      arr.forEach(function (x) { sum += x; if (x > max) max = x; });
      return { mean: sum / arr.length, max: max, n: arr.length };
    }
    out.power = agg(pw);
    out.vram = agg(vr);
    var t0 = Number(rows[0].timestamp), t1 = Number(rows[rows.length - 1].timestamp);
    if (isFinite(t0) && isFinite(t1) && t1 > t0) out.span = t1 - t0;
    return out;
  }

  /* ---------- 能效估算（1.6 风险1） ----------
     任务书：仅在功率与输出 Token 同时间段、同设备范围、覆盖足够时给出能效；
     按样本间隔步进积分（不用"均值功率 × 窗口时长"外推——loadHardware 固定
     近 24h，7d/30d/自定义窗口下外推会失真）；选中单个档案且其未覆盖窗口内
     全部流量时，整卡功耗（含其它档案空转）无法归因 → 隐藏比值并说明原因。
     纯函数，便于 check_frontend 直接单测（LM.perf._energyEstimate 导出）。 */
  var ENERGY_GAP_MAX_S = 120;      /* 采样周期 15s；间隔超过它视为缺失，不跨隙外推 */
  var ENERGY_COVERAGE_MIN = 0.5;   /* 积分覆盖 < 报告窗口 50% → 覆盖不足，不给比值 */

  /** rows=硬件遥测样本；winSecs=报告窗口秒数（rangeSeconds()，null=未知）；
      outputTokens=窗口输出 Token；profileFilter=选中档案 id（""=未选）；
      profiles=stats.profiles（归因检查用）。返回 {ok,kwh,coveredS,coverage}
      或 {ok:false,reason}。 */
  function energyEstimate(rows, winSecs, outputTokens, profileFilter, profiles) {
    rows = rows || [];
    if (!rows.length) return { ok: false, reason: "无硬件遥测数据" };
    if (!(winSecs > 0)) return { ok: false, reason: "报告窗口时长未知（全部历史），不估算能效" };
    var kwh = 0, covered = 0;
    for (var i = 0; i + 1 < rows.length; i++) {
      var t0 = Number(rows[i].timestamp), t1 = Number(rows[i + 1].timestamp);
      var p = Number(rows[i].gpu_power);
      var dt = t1 - t0;
      if (!isFinite(t0) || !isFinite(t1) || !isFinite(p) || p < 0) continue;
      if (dt <= 0 || dt > ENERGY_GAP_MAX_S) continue; /* 长间隙/重复时间戳不参与积分 */
      kwh += (p / 1000) * (dt / 3600);
      covered += dt;
    }
    if (covered <= 0) return { ok: false, reason: "功率样本间隔不足，无法积分" };
    var coverage = covered / winSecs;
    if (coverage < ENERGY_COVERAGE_MIN) {
      return { ok: false, reason: "遥测仅覆盖报告窗口的 " + Math.round(coverage * 100)
        + "%（硬件遥测最多回溯 24 小时），覆盖不足，不估算能效" };
    }
    if (profileFilter) {
      var total = 0, mine = 0;
      (profiles || []).forEach(function (pr) {
        var n = Number(pr.n) || 0;
        total += n;
        if (String(pr.profile_id) === String(profileFilter)) mine += n;
      });
      if (total > 0 && mine < total) {
        return { ok: false, reason: "选中档案仅占窗口内流量的 " + Math.round((mine / total) * 100)
          + "%，整卡功耗无法归因到单个档案，不给能效比值" };
      }
    }
    if (!(outputTokens > 0)) return { ok: false, reason: "窗口内无输出 Token，不估算能效" };
    return { ok: true, kwh: kwh, coveredS: covered, coverage: coverage };
  }

  function buildReport() {
    var lines = [];
    var st = state.stats;
    var now = new Date();
    lines.push("# TokenMonitor 性能报告");
    lines.push("");
    lines.push("- 生成时间：" + fmtTs(now.getTime() / 1000, true));
    lines.push("- 时间范围：" + rangeLabel());
    lines.push("- 请求数：" + (st ? st.n : 0)
      + (st && st.n ? "（服务端全量聚合" + (state.truncated ? "；已达 50000 行上限，统计基于最近部分" : "") + "）" : ""));
      // §12-R2（§4）：报告范围元数据——筛选条件 / 服务来源 / 模型 / 配置档案
      var fparts = [];
      if (state.filters.finish) fparts.push("finish=" + state.filters.finish);
      if (state.filters.instance_id) fparts.push("instance=" + state.filters.instance_id);
      if (state.filters.reuse) fparts.push("reuse=" + state.filters.reuse);
      if (state.profileFilter) {
        fparts.push("profile=" + (profileName(state.profileFilter) || ("#" + state.profileFilter)));
      }
      lines.push("- 筛选条件：" + (fparts.length ? fparts.join("；") : "无"));
      lines.push("- 服务来源：" + (state.statsServerId != null ? ("server #" + state.statsServerId) : "当前服务"));
      var profModels = [];
      ((st && st.profiles) || []).forEach(function (p) {
        var cfg = null;
        state.configs.forEach(function (c) { if (String(c.id) === String(p.profile_id)) cfg = c.config; });
        var mm = cfg && cfg.model;
        if (mm && profModels.indexOf(mm) === -1) profModels.push(mm);
      });
      lines.push("- 模型：" + (profModels.length ? profModels.join("、") : "—"));
      lines.push("- 配置档案：" + (((st && st.profiles) || []).length) + " 份"
        + (state.profileFilter ? "（已筛选当前档案）" : ""));
      lines.push("- 数据说明：只含性能指标，不含请求正文/回答内容；缺失指标不推算、不造默认值。");
      lines.push("- 推理质量列为引擎行为观测（恢复次数 / 重复覆盖率），不是回答正确性判定。");
      lines.push("");

    if (!st || !st.n) {
      lines.push("当前筛选范围内没有请求数据，无法生成统计。");
      lines.push("");
    } else {
      /* 摘要 */
      lines.push("## 摘要");
      lines.push("");
      lines.push("- 输出 Token 共 " + fmtNum(st.tokens.output)
        + "；缓存读取率 " + fmtPct(st.cache_reuse_rate)
        + "；草稿加权接受率 " + fmtPct(st.drafts.rate));
      lines.push("- Decode tok/s：均值 " + fmtNum(st.decode_tok_s.mean, 1)
        + " / 中位 " + fmtNum(st.decode_tok_s.median, 1)
        + " / P95 " + fmtNum(st.decode_tok_s.p95, 1));
      lines.push("- 首 Token：均值 " + fmtNum(st.first_token_s.mean, 2)
        + " s / 中位 " + fmtNum(st.first_token_s.median, 2)
        + " s / P95 " + fmtNum(st.first_token_s.p95, 2) + " s");
      lines.push("- 排队：均值 " + fmtNum(st.queue_s.mean, 2) + " s / 中位 " + fmtNum(st.queue_s.median, 2) + " s");
      lines.push("");

      /* 按配置性能（含窗口与样本数） */
      lines.push("## 按配置性能");
      lines.push("");
      lines.push("| 配置 | 样本 | 生效窗口 | Decode 均值 | 中位 | P95 | 首 Token 均值 | 接受率 | 草稿覆盖 | 命中率 | 输出 Token | 缓存复用 |");
      lines.push("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |");
      (st.profiles || []).forEach(function (p) {
        var name = p.profile_id === null || p.profile_id === undefined
          ? "未知配置" : (p.name || profileName(p.profile_id));
        lines.push("| " + name
          + " | " + p.n
          + " | " + fmtTs(p.first_ts) + " → " + fmtTs(p.last_ts)
          + " | " + fmtNum(p.decode_tok_s.mean, 1)
          + " | " + fmtNum(p.decode_tok_s.median, 1)
          + " | " + fmtNum(p.decode_tok_s.p95, 1)
          + " | " + fmtNum(p.first_token_s.mean, 2)
          + " | " + fmtPct(p.drafts.rate)
          + " | " + fmtPct(p.drafts.coverage)
          + " | " + fmtPct(p.hit_rate.mean)
          + " | " + fmtNum(p.tokens.output)
          + " | " + fmtPct(p.cache_reuse_rate) + " |");
      });
      var thin = (st.profiles || []).filter(function (p) { return p.n < 5; });
      if (thin.length) {
        lines.push("");
        lines.push("> 样本数不足（<5）的配置：以上数字仅供参考，不构成调参依据。");
      }
      lines.push("");

      /* 上下文长度分桶 */
      lines.push("## 上下文长度分桶（按 Prompt Token）");
      lines.push("");
      if (!(st.context_buckets || []).length) {
        lines.push("无可用数据（请求缺少 prompt 长度）。");
      } else {
        lines.push("| 区间 | 样本 | Decode 均值 | 中位 | P95 | 首 Token 均值 | 接受率 | 缓存复用 |");
        lines.push("| --- | --- | --- | --- | --- | --- | --- | --- |");
        st.context_buckets.forEach(function (b) {
          lines.push("| " + b.label
            + " | " + b.n
            + " | " + fmtNum(b.decode_mean, 1)
            + " | " + fmtNum(b.decode_median, 1)
            + " | " + fmtNum(b.decode_p95, 1)
            + " | " + fmtNum(b.ttft_mean, 2)
            + " | " + fmtPct(b.accept_rate)
            + " | " + fmtPct(b.cache_reuse_rate) + " |");
        });
      }
      lines.push("");

      /* 相关性分析 */
      lines.push("## 相关性分析（Pearson r）");
      lines.push("");
      lines.push("| 指标对 | r | 有效样本 | 判读 |");
      lines.push("| --- | --- | --- | --- |");
      CORR_LABELS.forEach(function (pair) {
        var c = (st.correlations || {})[pair[0]] || { r: null, n: 0 };
        lines.push("| " + pair[1]
          + " | " + (c.r === null || c.r === undefined ? "—" : Number(c.r).toFixed(3))
          + " | " + c.n
          + " | " + corrStrength(c.r) + " |");
      });
      lines.push("");
      lines.push("> r 仅反映当前样本内的线性相关；样本 <3 或任一侧无变化时无法计算（显示 —）。**相关不等于因果**。");
      lines.push("");

      /* 异常与稳定性 */
      var an = st.anomalies || {};
      lines.push("## 异常与稳定性");
      lines.push("");
      var finishParts = [];
      Object.keys(an.finish_counts || {}).forEach(function (k) {
        finishParts.push(k + " " + an.finish_counts[k]);
      });
      lines.push("- 结束分布：" + (finishParts.join("、") || "无数据"));
      lines.push("- 零输出请求：" + (an.zero_output || 0) + "；零速请求：" + (an.zero_decode || 0)
        + "；首 Token > 10s：" + (an.ttft_outliers_gt_10s || 0));
      if (an.ttft_outliers_small_ctx) {
        lines.push("- 小上下文（<32K）首 Token > 10s：" + an.ttft_outliers_small_ctx
          + " 条（此类请求通常不是 prefill 慢，建议查排队/采样/冷启动）。");
      }
      lines.push("- 非正常结束（非 stop）：" + (an.non_stop_finish || 0) + " 条");
      lines.push("");

      /* 1.7：请求分布——结束原因表（与 stats.anomalies.finish_counts 同源） */
      lines.push("## 请求分布（按结束原因）");
      lines.push("");
      var finishTotal = 0;
      Object.keys(an.finish_counts || {}).forEach(function (k) { finishTotal += an.finish_counts[k] || 0; });
      if (!finishTotal) {
        lines.push("无可用数据。");
      } else {
        lines.push("| 结束原因 | 数量 | 占比 |");
        lines.push("| --- | --- | --- |");
        Object.keys(an.finish_counts || {}).forEach(function (k) {
          var c2 = an.finish_counts[k] || 0;
          lines.push("| " + k + " | " + c2 + " | " + (finishTotal ? fmtPct(c2 / finishTotal) : "—") + " |");
        });
      }
      lines.push("");

      /* 基线对比（1.4.2 §5：选定档案时的同窗全量基线；1.6 #9：选定
         baseline_id 时仅该档案；服务端同口径计算） */
      if (state.baselineStats) {
        var blName = "";
        if (state.baseline) {
          state.configs.forEach(function (c) {
            if (String(c.id) === String(state.baseline)) blName = c.name || ("#" + c.id);
          });
        }
        var blDesc = state.baseline
          ? ("基线档案「" + (blName || ("#" + state.baseline)) + "」")
          : "同窗全量基线";
        lines.push("## 基线对比（当前档案 vs " + blDesc + "）");
        lines.push("");
        var bs = state.baselineStats;
        lines.push("| 指标 | 当前档案 | 基线 | Δ |");
        lines.push("| --- | --- | --- | --- |");
        var baseRows = [
          ["样本数", st.n, bs.n, null],
          ["Decode 均值 tok/s", st.decode_tok_s.mean, bs.decode_tok_s.mean, 1],
          ["Decode 中位 tok/s", st.decode_tok_s.median, bs.decode_tok_s.median, 1],
          ["Decode P95 tok/s", st.decode_tok_s.p95, bs.decode_tok_s.p95, 1],
          ["首 Token 均值 s", st.first_token_s.mean, bs.first_token_s.mean, 2],
          ["草稿接受率", st.drafts.rate, bs.drafts.rate, "pct"],
          ["草稿覆盖率", st.drafts.coverage, bs.drafts.coverage, "pct"],
          ["命中率", st.hit_rate.mean, bs.hit_rate.mean, "pct"],
        ];
        baseRows.forEach(function (row) {
          var label = row[0], va = row[1], vb = row[2], kind = row[3];
          var fa = kind === "pct" ? fmtPct(va) : fmtNum(va, kind === undefined ? undefined : kind);
          var fb = kind === "pct" ? fmtPct(vb) : fmtNum(vb, kind === undefined ? undefined : kind);
          var d = "—";
          if (kind !== "pct" && kind !== null && va !== null && vb !== null && vb !== 0 && kind !== undefined) {
            d = ((va - vb) / Math.abs(vb) * 100).toFixed(1) + "%";
          } else if (kind === "pct" && va !== null && vb !== null) {
            d = ((va - vb) * 100).toFixed(1) + " pp";
          }
          lines.push("| " + label + " | " + fa + " | " + fb + " | " + d + " |");
        });
        lines.push("");
        lines.push("> " + (state.baseline
          ? "基线 = 同一时间窗、同筛选条件、仅基线档案「" + (blName || ("#" + state.baseline)) + "」的请求聚合。"
          : "基线 = 同一时间窗、同筛选条件、不限配置档案的全量请求聚合（含当前档案自身）。"));
        lines.push("");
      }

      /* 配置时间线（1.4.2：报告附最近变更，帮助解释跨窗口差异） */
      if (state.events.length) {
        lines.push("## 配置时间线（最近 " + Math.min(state.events.length, 20) + " 条）");
        lines.push("");
        state.events.slice(0, 20).forEach(function (e) {
          lines.push("- " + fmtTs(e.ts, true) + "：指纹 `" + String(e.fingerprint || "").slice(0, 12)
            + "…`（来源 " + (e.source || "—") + "）");
        });
        lines.push("");
      }

      /* 硬件与能效 */
      var hw = hwStats();
      lines.push("## 硬件与能效（近 24 小时遥测）");
      lines.push("");
      if (!hw.power && !hw.vram) {
        lines.push("无 GPU 遥测数据（或后端非 Strata），无法估算能效。");
      } else {
        if (hw.power) {
          lines.push("- GPU 功率：均值 " + hw.power.mean.toFixed(1) + " W / 峰值 " + hw.power.max.toFixed(1) + " W");
        } else {
          lines.push("- GPU 功率：无遥测（该机型/驱动未上报功率）");
        }
        if (hw.vram) {
          lines.push("- 显存占用：均值 " + fmtMemBytes(hw.vram.mean) + " / 峰值 " + fmtMemBytes(hw.vram.max));
        }
        /* 1.6 风险1：按样本间隔积分 + 覆盖/归因门槛，替代"均值×窗口"外推 */
        var en = energyEstimate(state.hardware, rangeSeconds(), st.tokens.output,
          state.profileFilter, st.profiles);
        if (en.ok) {
          lines.push("- 能效估算：≈ " + Math.round(st.tokens.output / en.kwh).toLocaleString("zh-CN")
            + " 输出 Token/kWh（按 " + (en.coveredS / 3600).toFixed(1) + " 小时遥测积分 "
            + en.kwh.toFixed(2) + " kWh，覆盖窗口 " + Math.round(en.coverage * 100) + "%）");
        } else if (!hw.power) {
          lines.push("- 能效估算：不可用（缺少功率遥测，不以配置值反推）");
        } else {
          lines.push("- 能效估算：" + en.reason);
        }
        lines.push("- 注：能耗口径 = 被监控 Strata 主机显卡功率传感器读数积分（15s 采样）；"
          + "不含 CPU/内存/存储/风扇的墙插功耗（整机功耗未测量，未接墙插功率计）；"
          + "系统页的组件功耗为另一采集来源，两者不可直接相加。");
      }
      lines.push("");

      /* 调优参考（任务书 §5：真实统计依据；相关≠因果；不主动发起基准） */
      lines.push("## 调优参考");
      lines.push("");
      var tips = [];
      var withData = (st.profiles || []).filter(function (p) { return p.n >= 3 && p.decode_tok_s.median !== null; });
      if (withData.length >= 2) {
        withData.sort(function (x, y) { return y.decode_tok_s.median - x.decode_tok_s.median; });
        var best = withData[0], worst = withData[withData.length - 1];
        tips.push("Decode 中位最高：" + (best.name || profileName(best.profile_id))
          + "（" + fmtNum(best.decode_tok_s.median, 1) + " tok/s，n=" + best.n + "）；最低："
          + (worst.name || profileName(worst.profile_id)) + "（"
          + fmtNum(worst.decode_tok_s.median, 1) + " tok/s，n=" + worst.n + "）。");
        // 主要参数差异（最多 3 项）
        var cfgA = null, cfgB = null;
        state.configs.forEach(function (c) {
          if (best.profile_id !== null && c.id === best.profile_id) cfgA = c.config || {};
          if (worst.profile_id !== null && c.id === worst.profile_id) cfgB = c.config || {};
        });
        if (cfgA && cfgB) {
          var diffKeys = [];
          CFG_LABELS.forEach(function (pair) {
            var k = pair[0];
            if (fmtCfgVal(cfgA[k]) !== fmtCfgVal(cfgB[k])) diffKeys.push(pair[1] + "：" + fmtCfgVal(cfgA[k]) + " vs " + fmtCfgVal(cfgB[k]));
          });
          if (diffKeys.length) {
            tips.push("主要参数差异（前 3 项）：" + diffKeys.slice(0, 3).join("；") + "。");
          }
        }
      }
      var ca2 = (st.correlations || {}).accept_vs_decode || {};
      if (ca2.r !== null && ca2.r !== undefined) {
        tips.push("草稿接受率与 Decode 速度呈" + corrStrength(ca2.r) + "（r=" + Number(ca2.r).toFixed(3)
          + "，n=" + ca2.n + "）——仅供排查方向，不构成因果结论。");
      }
      var cr2 = (st.correlations || {}).reuse_vs_prefill || {};
      if (cr2.r !== null && cr2.r !== undefined) {
        tips.push("缓存读取率与 Prefill 速度呈" + corrStrength(cr2.r) + "（r=" + Number(cr2.r).toFixed(3)
          + "，n=" + cr2.n + "）——仅供排查方向，不构成因果结论。");
      }
      if ((an.non_stop_finish || 0) > 0 || (an.zero_output || 0) > 0 || (an.ttft_outliers_gt_10s || 0) > 0) {
        tips.push("存在非正常结束/零输出/首 Token 超 10s 的请求，建议先检查引擎日志与负载，再考虑调参。");
      }
      if (st.n < 5) {
        tips.push("当前样本量较低（n=" + st.n + "），以上统计仅供初步参考。");
      }
      if (state.truncated) {
        tips.push("数据已达 50000 行统计上限，结果基于最近的部分请求。");
      }
      if (!tips.length) {
        tips.push("样本或可比数据不足，暂无调优建议。");
      }
      tips.forEach(function (t) { lines.push("- " + t); });
      lines.push("- 本报告基于既有遥测生成，未主动发起任何基准测试；参数对比未控制变量（模型/上下文/并发/硬件可能不同）。");
      lines.push("");
    }

    /* 配置档案明细（1.4.0 原有内容） */
    lines.push("## 配置档案明细");
    lines.push("");
    if (!state.configs.length) {
      lines.push("暂无配置档案。");
    }
    state.configs.forEach(function (c, i) {
      lines.push("### " + (c.name || "档案 #" + (i + 1)) + "（`" + c.fingerprint + "`）");
      lines.push("");
      lines.push("- 生效窗口：" + fmtTs(c.first_seen, true) + " → " + fmtTs(c.last_seen, true));
      var cfg = c.config || {};
      lines.push("- 模型：" + (cfg.model || "—") + "；引擎：" + (c.engine_version || cfg.engine_version || "—"));
      CFG_LABELS.forEach(function (pair) {
        var v = cfg[pair[0]];
        if (v === null || v === undefined) return;
        lines.push("- " + pair[1] + "：" + fmtCfgVal(v));
      });
      if (c.note) lines.push("- 备注：" + c.note);
      lines.push("");
    });
    return lines.join("\n");
  }

  /* 1.7：报告 UI 渲染——buildReport 的 Markdown 是唯一数据源（UI 与导出共用，
     样本量/统计天然对得上）；UI 侧把连续表格行分组还原为真实 <table>（复用
     table-full 基线：sticky 表头/数字右对齐），长明细节（配置档案明细/配置
     时间线）默认折叠；导出文件仍是标准 Markdown 表格，不引入第三方库。 */
  function inlineMd(s) {
    return esc(s)
      .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
      .replace(/`([^`]+)`/g, "<code>$1</code>");
  }
  function mdCells(line) {
    return line.replace(/^\|\s?/, "").replace(/\s?\|$/, "").split("|").map(function (c) { return c.trim(); });
  }
  function mdTableHtml(block) {
    var head = null, body = [];
    block.forEach(function (ln) {
      var cells = mdCells(ln);
      if (cells.length && cells.every(function (c) { return /^:?-{2,}:?$/.test(c); })) return; // 分隔行 | --- |
      if (!head) { head = cells; return; }
      body.push(cells);
    });
    if (!head) return "";
    var html = '<div class="table-wrap"><table class="table-full table-perf-report"><thead><tr>';
    head.forEach(function (h) { html += "<th>" + inlineMd(h) + "</th>"; });
    html += "</tr></thead><tbody>";
    body.forEach(function (cells) {
      html += "<tr>";
      cells.forEach(function (c) { html += "<td>" + inlineMd(c) + "</td>"; });
      html += "</tr>";
    });
    return html + "</tbody></table></div>";
  }
  /* 单行/短段 Markdown → HTML（标题/列表/引用/行内 code；不引入第三方库） */
  function reportInline(seg) {
    return esc(seg)
      .replace(/^### (.*)$/gm, "<h4>$1</h4>")
      .replace(/^## (.*)$/gm, "<h3>$1</h3>")
      .replace(/^# (.*)$/gm, "<h3>$1</h3>")
      .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
      .replace(/^&gt; (.*)$/gm, '<div class="stat-hint">$1</div>')
      .replace(/`([^`]+)`/g, "<code>$1</code>")
      .replace(/^- (.*)$/gm, '<div class="perf-report-li">$1</div>')
      .replace(/\n[ \t]*\n+/g, "\n") // 压缩空行，避免 <br> 串出大段空白
      .replace(/\n/g, "<br>");
  }
  /* 长明细节默认折叠（任务书：报告长内容折叠）；### 子标题保留在折叠体内 */
  var REPORT_COLLAPSE_PREFIXES = ["配置档案明细", "配置时间线"];
  function reportHtml(md) {
    var lines = String(md).split("\n");
    var out = [];
    var i = 0;
    while (i < lines.length) {
      var ln = lines[i];
      if (/^\|/.test(ln)) {
        var block = [];
        while (i < lines.length && /^\|/.test(lines[i])) { block.push(lines[i]); i++; }
        out.push(mdTableHtml(block));
        continue;
      }
      var hm = /^(##|###)\s+(.*)$/.exec(ln);
      if (hm && hm[1] === "##" && REPORT_COLLAPSE_PREFIXES.some(function (p) { return hm[2].indexOf(p) === 0; })) {
        var bodyLines = [];
        i++;
        while (i < lines.length && !/^#{1,2}\s/.test(lines[i])) { bodyLines.push(lines[i]); i++; }
        out.push('<details class="report-collapsible"><summary>' + inlineMd(hm[2])
          + '</summary><div class="report-collapsible-body">' + reportInline(bodyLines.join("\n")) + "</div></details>");
        continue;
      }
      out.push(reportInline(ln));
      i++;
    }
    return out.join("");
  }
  function renderReport() {
    var box = $("perfReport");
    if (!box) return;
    box.innerHTML = reportHtml(buildReport());
  }

  function exportReport() {
    var md = buildReport();
    var blob = new Blob([md], { type: "text/markdown;charset=utf-8" });
    var a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = "tokenmonitor-perf-report-"
      + new Date().toISOString().slice(0, 10) + ".md";
    document.body.appendChild(a);
    a.click();
    setTimeout(function () {
      URL.revokeObjectURL(a.href);
      a.remove();
    }, 0);
    LM.ui.toast("报告已导出", "success");
  }

  /* ---------- 装配 ---------- */

  /* 1.6 #7：能力横幅——llama.cpp 后端无请求级数据时，在页顶说明原因与
     "自动刷新已降为能力探测"（与"筛选结果为空"明确区分） */
  function renderUnsupported() {
    var box = $("perfUnsupported");
    if (!box) return;
    if (state.unsupported) {
      box.hidden = false;
      box.innerHTML = '<div class="stat-hint">⚠ ' + esc(state.unsupported) +
        '——请求历史、统计与配置时间线仅由 Strata 后端产生；自动刷新已降为能力探测，切回 Strata 后自动恢复。</div>';
    } else {
      box.hidden = true;
      box.innerHTML = "";
    }
  }

  var STALE_DOMAIN_LABELS = {
    configs: "配置列表", stats: "统计", hardware: "硬件遥测",
    events: "配置时间线", requests: "请求列表",
  };

  /* 1.6 风险2：「刷新失败」提示条——失败时刻 + 失败域 + 保留说明
     （与 #7 能力横幅明确区分：能力横幅=后端无此数据，本条=取数失败） */
  function renderStaleNote() {
    var box = $("perfStaleNote");
    if (!box) return;
    var doms = Object.keys(state.failedDomains || {});
    if (!doms.length) { box.hidden = true; box.innerHTML = ""; return; }
    var names = doms.map(function (d) { return STALE_DOMAIN_LABELS[d] || d; }).join("、");
    var t = state.failedAt ? new Date(state.failedAt) : null;
    var ts = t ? pad2(t.getHours()) + ":" + pad2(t.getMinutes()) + ":" + pad2(t.getSeconds()) : "—";
    box.hidden = false;
    box.innerHTML = '<div class="stat-hint">⚠ ' + ts + " 刷新失败：" + esc(names)
      + '——展示同筛选上次成功数据；点击"刷新"重试。</div>';
  }

  /* 1.7：分析统计条——当前范围/样本数/配置数/未归属/Decode 中位/首 Token P95/草稿接受率
     （与报告、CSV 同源：state.stats 服务端全量聚合；无数据时全 "—" + 提示。
      1.6 审查修复：配置数只计已识别档案；未归属请求数单独一格，仅 >0 时显示） */
  function renderStatsStrip() {
    var box = $("perfStatsStrip");
    if (!box) return;
    var st = state.stats;
    function cell(label, value) {
      return '<div class="perf-stat-cell"><span class="psc-label">' + esc(label)
        + '</span><span class="psc-value">' + esc(value) + "</span></div>";
    }
    if (!st || !st.n) {
      box.innerHTML = cell("当前范围", rangeLabel()) + cell("样本数", "—")
        + cell("配置数", "—") + cell("Decode 中位", "—") + cell("首 Token P95", "—")
        + cell("草稿接受率", "—")
        + '<div class="stat-hint perf-strip-hint">当前筛选范围内无请求数据。</div>';
      return;
    }
    var dt = st.decode_tok_s || {}, ft = st.first_token_s || {}, dr = st.drafts || {};
    box.innerHTML = cell("当前范围", rangeLabel())
      + cell("样本数", fmtNum(st.n))
      + cell("配置数", fmtNum((st.profiles || []).length))
      + ((st.unassigned && st.unassigned.n > 0)
          ? cell("未归属", fmtNum(st.unassigned.n)) : "")
      + cell("Decode 中位", fmtNum(dt.median, 1) + " tok/s")
      + cell("首 Token P95", fmtNum(ft.p95, 2) + " s")
      + cell("草稿接受率", fmtPct(dr.rate));
  }

  /* §12-R2（§4）：全局生效筛选条——筛选控件在请求历史视图内，但影响统计条/
     报告/对比（所有视图）；此处始终显示生效条件 + 一键清除（旧版切到其他
     视图后生效筛选不可见，用户忘记自己还在筛选中）。 */
  function renderFilterActive() {
    var bar = $("perfFilterActive");
    if (!bar) return;
    var parts = [];
    if (state.filters.finish) parts.push("结束原因=" + state.filters.finish);
    if (state.filters.instance_id) parts.push("实例=" + state.filters.instance_id);
    if (state.filters.reuse) {
      parts.push("缓存复用=" + (state.filters.reuse === "reused" ? "有" : "无"));
    }
    if (state.profileFilter) {
      var pn = profileName(state.profileFilter);
      parts.push("配置档案=" + (pn || ("#" + state.profileFilter)));
    }
    var txt = $("perfFilterActiveText");
    var clr = $("perfFilterClear");
    if (!parts.length) {
      bar.hidden = true;
      if (clr) clr.hidden = true;
      if (txt) txt.textContent = "";
      return;
    }
    bar.hidden = false;
    if (txt) txt.textContent = "当前筛选：" + parts.join(" · ");
    if (clr) clr.hidden = false;
  }

  /* 1.7：视图切换——只显示当前视图容器（.perf-view[hidden] 兜底见 pages.css） */
  var VIEW_CONTAINERS = {
    compare: "perfViewCompare", timeline: "perfViewTimeline",
    requests: "perfViewRequests", report: "perfViewReport",
  };
  function showView(v) {
    if (!VIEW_CONTAINERS[v]) return;
    state.view = v;
    Object.keys(VIEW_CONTAINERS).forEach(function (k) {
      var el = $(VIEW_CONTAINERS[k]);
      if (el) el.hidden = (k !== v);
    });
  }

  function renderAll() {
    renderUnsupported();
    renderStaleNote(); // 1.6 风险2
    renderStatsStrip(); // 1.7
    renderFilterActive(); // §12-R2（§4）
    renderConfigs();
    renderCompare();
    renderProfileFilter();
    renderRequests();
    renderEvents();
    renderReport();
  }

  function bind() {
    if (state.bound) return;
    state.bound = true;
    if (LM.ui && LM.ui.segmented) {
      LM.ui.segmented($("perfRange"), RANGES, state.range, function (v) {
        state.range = v;
        var cr = $("perfCustomRange");
        if (cr) cr.hidden = v !== "custom";
        refresh();
      });
    }
    /* 1.7：视图切换（配置对比/配置时间线/请求历史/性能报告） */
    if (LM.ui && LM.ui.segmented) {
      LM.ui.segmented($("perfViewSeg"), [
        { value: "compare", label: "配置对比" },
        { value: "timeline", label: "配置时间线" },
        { value: "requests", label: "请求历史" },
        { value: "report", label: "性能报告" },
      ], state.view, function (v) { showView(v); });
    }
    showView(state.view); // 1.7：初始视图以 state 为准同步一次（不依赖 HTML hidden 属性）
    var ps = $("perfStart"), pe = $("perfEnd");
    if (ps) ps.addEventListener("change", function () {
      state.customStart = ps.value || "";
      refresh();
    });
    if (pe) pe.addEventListener("change", function () {
      state.customEnd = pe.value || "";
      refresh();
    });
    var rb = $("perfRefreshBtn");
    if (rb) rb.addEventListener("click", function () { refresh(); });
    var pf = $("perfProfileFilter");
    if (pf) pf.addEventListener("change", function () {
      state.profileFilter = pf.value;
      reloadFiltered();
    });
    /* 1.4.2：结束原因 / 实例 / 缓存复用筛选（后端 /api/perf/requests|stats|csv 同口径） */
    var ff = $("perfFinishFilter");
    if (ff) ff.addEventListener("change", function () {
      state.filters.finish = ff.value;
      reloadFiltered();
    });
    var rf = $("perfReuseFilter");
    if (rf) rf.addEventListener("change", function () {
      state.filters.reuse = rf.value;
      reloadFiltered();
    });
    var inf = $("perfInstanceFilter");
    if (inf) inf.addEventListener("change", function () {
      state.filters.instance_id = inf.value.trim();
      reloadFiltered();
    });
    /* §12-R2（§4）：一键清除全部筛选（同步控件值 + 重新拉取） */
    var fclr = $("perfFilterClear");
    if (fclr) fclr.addEventListener("click", function () {
      state.filters.finish = "";
      state.filters.instance_id = "";
      state.filters.reuse = "";
      state.profileFilter = "";
      var ff0 = $("perfFinishFilter"); if (ff0) ff0.value = "";
      var inf0 = $("perfInstanceFilter"); if (inf0) inf0.value = "";
      var rf0 = $("perfReuseFilter"); if (rf0) rf0.value = "";
      var pf0 = $("perfProfileFilter"); if (pf0) pf0.value = "";
      reloadFiltered();
    });
    var bl = $("perfBaselineFilter");
    if (bl) bl.addEventListener("change", function () {
      state.baseline = bl.value;
      loadStats().then(function () { renderReport(); renderStaleNote(); }); // 1.6 风险2
    });
    var mb = $("perfMoreBtn");
    if (mb) mb.addEventListener("click", function () {
      /* 1.6 #8：offset 推进已移入 loadRequests（按本页行数），并发由
         moreLoading 护栏拦截 */
      loadRequests(false).then(renderRequests);
    });
    var eb = $("perfExportBtn");
    if (eb) eb.addEventListener("click", exportReport);
    var cb = $("perfCsvBtn");
    if (cb) cb.addEventListener("click", function () {
      // 遵守当前时间范围 + 档案筛选（与请求历史一致）+ 用户排序
      //（1.6.0 问题1：旧实现丢排序 → 导出顺序与屏幕不一致）；
      // 后端 UTF-8 BOM，Excel 直开
      var qs = filterQuery(sortParams());
      window.location.href = "/api/perf/requests.csv" + (qs ? "?" + qs : "");
      LM.ui.toast("CSV 导出已开始", "success");
    });
    /* 1.7：请求行展开 + 1.6 阶段二列头排序（事件委托——表格 innerHTML 重建不丢监听） */
    var rw = $("perfRequestsWrap");
    if (rw) rw.addEventListener("click", function (ev) {
      var btn = ev.target && ev.target.closest ? ev.target.closest("[data-req-toggle]") : null;
      if (btn) { toggleReq(btn.getAttribute("data-req-toggle")); return; }
      var th = ev.target && ev.target.closest ? ev.target.closest(".perf-sort-th") : null;
      if (th) {
        var key = th.getAttribute("data-sort");
        if (state.sortKey === key) {
          state.sortOrder = state.sortOrder === "asc" ? "desc" : "asc";
        } else {
          state.sortKey = key;
          state.sortOrder = "desc";
        }
        loadRequests(true).then(renderRequests);
      }
    });
    /* 1.7：指纹复制（委托挂在对比容器——innerHTML 重建不丢监听） */
    var cw = $("perfCompareWrap");
    if (cw) cw.addEventListener("click", function (ev) {
      var btn = ev.target && ev.target.closest ? ev.target.closest("[data-copy-fp]") : null;
      if (!btn) return;
      var fp = btn.getAttribute("data-copy-fp") || "";
      if (typeof navigator !== "undefined" && navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(fp).then(function () {
          LM.ui.toast("指纹已复制", "success");
        }, function () {
          LM.ui.toast("复制失败，请手动选择", "warning");
        });
      } else {
        LM.ui.toast("当前环境不支持自动复制", "warning");
      }
    });
    /* 1.6 阶段二：详情面板指纹复制（委托同对比容器模式） */
    var cd = $("perfCfgDetail");
    if (cd) cd.addEventListener("click", function (ev) {
      var btn = ev.target && ev.target.closest ? ev.target.closest("[data-copy-fp]") : null;
      if (!btn) return;
      var fp = btn.getAttribute("data-copy-fp") || "";
      if (typeof navigator !== "undefined" && navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(fp).then(function () {
          LM.ui.toast("指纹已复制", "success");
        }, function () {
          LM.ui.toast("复制失败，请手动选择", "warning");
        });
      } else {
        LM.ui.toast("当前环境不支持自动复制", "warning");
      }
    });
  }

  function show() {
    bind();
    refresh();
  }

  /* 请求级筛选变化：重载请求表 + 统计（基线随 stats 一起返回） */
  function reloadFiltered() {
    return Promise.all([loadRequests(true), loadStats()]).then(function () {
      // §12-R2（§4）：筛选变化立即同步所有相关区域——统计条此前缺失
      //（顶部统计条停留在旧筛选值，直到下次自动刷新才恢复）；配置详情/列表同步。
      renderStatsStrip();
      renderFilterActive();
      renderRequests();
      renderConfigs();
      renderCompare();
      renderReport();
      renderStaleNote(); // 1.6 风险2：筛选切换后同步失败域提示
    });
  }

  window.LM = window.LM || {};
  // 1.5.0 B4：refreshAuto 供 app.js "perfAuto" poller 调用（不重置分页/筛选）
  // 1.6 风险1：_energyEstimate 导出仅供 check_frontend 单测（纯函数，无 DOM 依赖）
  // 1.6 风险2：_state 导出仅供 check_frontend 行为测试（failedDomains/statsSeq）
  // 1.7：_showView/_toggleReq/_reportHtml 导出仅供 check_frontend 行为测试
  // 1.6.0 RC二节：_reqIdentity/_dedupeById 导出仅供 check_frontend 单测（纯函数）
  LM.perf = { show: show, refresh: refresh, refreshAuto: refreshAuto, _energyEstimate: energyEstimate, _state: state,
    _showView: showView, _toggleReq: toggleReq, _reportHtml: reportHtml,
    _reqIdentity: reqIdentity, _dedupeById: dedupeById };
})();
