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
    ["reuse_vs_prefill", "缓存复用率 vs Prefill 速度"],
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
    profileFilter: "",
    compare: [],
    stats: null,       // /api/perf/stats 的 stats 块（服务端全量聚合）
    truncated: false,  // 统计行数达到 50000 上限被截断
    baseline: "",       // 1.6 #9：基线档案 id（""=不传，后端按 1.4.2 语义回退）
    baselineStats: null, // 1.4.2：选定档案时的同窗全量基线（/api/perf/stats 的 baseline 块）
    filters: { finish: "", instance_id: "", reuse: "" }, // 1.4.2：请求级筛选
    events: [],        // 1.4.2：配置变更时间线（/api/perf/config-events）
    hardware: [],      // /api/strata/hardware-trend 近 24h 序列（非 Strata 时为空）
    loading: false,
    editing: null, // { id, field: "name"|"note" } 内联编辑态
    /* 1.6 风险2：失败保留与过期响应防护 */
    statsSeq: 0,          // stats 序号——筛选切换后丢弃在途旧参数响应
    cycleOk: 0,           // 本轮刷新成功域数（refresh/refreshAuto 重置）
    failedDomains: {},    // 域 → 最近失败时刻（configs/stats/hardware/events/requests）
    failedAt: 0,          // 最近一次失败时刻（0 = 当前无失败域）
    lastGoodFilterKey: "",  // 上次成功 stats 对应的用户筛选快照（filterKey）
    lastGoodStats: null,  // 上次成功的 stats/truncated/baselineStats（同筛选失败时保留）
    lastGoodTruncated: false,
    lastGoodBaselineStats: null,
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

  function fmtDur(v) {
    if (v === null || v === undefined || isNaN(v)) return "—";
    var s = Number(v);
    if (s < 10) return s.toFixed(2) + " s";
    if (s < 600) return s.toFixed(1) + " s";
    return Math.floor(s / 60) + " min " + Math.round(s % 60) + " s";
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
     自定义：起止日期各按本地日 00:00 起算，结束日含全天（+86399s）；
     1.6 #9：先对起止日期排序再构造边界——旧版对时间戳对调，反选时
     起点落在晚日 23:59:59 而非早日 00:00。 */
  function bounds() {
    if (state.range === "custom") {
      var sd = state.customStart || "", ed = state.customEnd || "";
      if (sd && ed && ed < sd) { var td = sd; sd = ed; ed = td; }
      var s = sd ? new Date(sd + "T00:00:00").getTime() / 1000 : null;
      var e = ed ? new Date(ed + "T00:00:00").getTime() / 1000 + 86399 : null;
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

  function loadRequests(reset) {
    if (reset) { state.offset = 0; state.requests = []; state.moreLoading = false; }
    /* 1.6 #8：load-more 并发护栏——在途页重复点击直接忽略；reqSeq 丢弃
       过期响应（如筛选变化触发重置后仍在途的旧页） */
    if (!reset && state.moreLoading) return Promise.resolve();
    var token = ++state.reqSeq;
    if (!reset) state.moreLoading = true;
    var qs = filterQuery();
    var url = "/api/perf/requests?limit=" + state.limit + "&offset=" + state.offset
      + (qs ? "&" + qs : "");
    return LM.api.get(url).then(function (data) {
      if (token !== state.reqSeq) return;
      state.total = (data && data.total) || 0;
      var rows = (data && data.requests) || [];
      if (reset) state.requests = rows;
      else state.requests = state.requests.concat(rows);
      /* 1.6 #8：offset 按"本页"行数推进——旧版累加 requests.length，
         序列变 0,200,600,1100（跳页又重复）；失败不推进，下次点击
         重试同一页。reset 分支同样推进（check_frontend #8 回归修复）：
         首屏 200 行后 offset 必须=200，否则首次「加载更多」重复请求
         offset=0（序列变 0,0,200,400）；且 loadRequestsLoaded 的
         已加载窗口 [0,offset) 依赖 offset==requests.length 不变量 */
      state.offset += rows.length;
      markOk("requests");
    }).catch(function () {
      if (token !== state.reqSeq) return;
      /* 1.6 风险2：reset 失败仍清空（offset 不变量优先），但标记失败域供提示条 */
      if (reset) { state.requests = []; state.total = 0; }
      markFailed("requests");
    }).then(function () {
      if (token === state.reqSeq) state.moreLoading = false;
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

  /* 1.4.2：配置变更时间线（只观测不推断；ts 倒序，最多 500 条） */
  function loadEvents() {
    return LM.api.get("/api/perf/config-events?limit=500").then(function (data) {
      state.events = (data && data.events) || [];
      markOk("events");
    }).catch(function () {
      /* 1.6 风险2：失败保留旧时间线（无筛选依赖，恒可保留） */
      markFailed("events");
    });
  }

  function refresh() {
    if (state.loading) return Promise.resolve();
    state.loading = true;
    state.cycleOk = 0; // 1.6 风险2：本轮成功域计数重置
    /* 1.6 #7：无能力时只探测 configs（自愈：切回 Strata 后能力恢复，
       全量刷新自动回来） */
    var jobs = state.unsupported ? [loadConfigs()]
      : [loadConfigs(), loadRequests(true), loadStats(), loadHardware(), loadEvents()];
    return Promise.all(jobs).then(function () {
      state.loading = false;
      renderCycle();
    }, function () {
      state.loading = false;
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
    state.loading = true;
    state.cycleOk = 0; // 1.6 风险2
    var jobs = state.unsupported ? [loadConfigs()]  // 1.6 #7：无能力只探测
      : [loadConfigs(), loadRequestsLoaded(), loadStats(), loadHardware(), loadEvents()];
    return Promise.all(jobs).then(function () {
      state.loading = false;
      renderCycle();
    }, function () {
      state.loading = false;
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
     未成功）时退化为拉一页。失败保留旧数据。 */
  function loadRequestsLoaded() {
    var lim = state.offset || state.limit;
    var qs = filterQuery();
    var url = "/api/perf/requests?limit=" + lim + "&offset=0" + (qs ? "&" + qs : "");
    return LM.api.get(url).then(function (data) {
      state.total = (data && data.total) || 0;
      state.requests = (data && data.requests) || [];
      markOk("requests");
    }).catch(function () {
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

  function renderConfigs() {
    var box = $("perfConfigs");
    if (!box) return;
    if (!state.configs.length) {
      box.innerHTML = '<div class="stat-hint">暂无配置档案——采集到 Strata /metrics 后自动生成。</div>';
      return;
    }
    var html = "";
    state.configs.forEach(function (c, i) {
      var cfg = c.config || {};
      var checked = state.compare.indexOf(c.id) >= 0;
      var editing = state.editing && state.editing.id === c.id
        ? state.editing.field : null;
      html += '<div class="card perf-config-card' + (checked ? " selected" : "") + '">'
        + '<label class="perf-config-check"><input type="checkbox" data-cmp="' + c.id + '"'
        + (checked ? " checked" : "") + ' aria-label="选择对比"> 对比</label>'
        + '<div class="perf-config-main">'
        + (editing
          ? '<div class="perf-config-edit">'
            + '<input class="input small" type="text" data-edit-input="' + c.id + '"'
            + ' value="' + esc(editing === "name" ? (c.name || "") : (c.note || ""))
            + '" placeholder="' + (editing === "name" ? "档案名称（留空 = 自动编号）" : "备注（可留空）") + '">'
            + '<button class="btn primary small" data-edit-save="' + c.id + '" type="button">保存</button>'
            + '<button class="btn subtle small" data-edit-cancel="' + c.id + '" type="button">取消</button>'
            + "</div>"
          : '<div class="perf-config-title">' + esc(c.name || ("档案 #" + (i + 1)))
            + ' <span class="perf-config-fp" title="指纹">' + esc(c.fingerprint) + "</span></div>")
        + '<div class="perf-config-meta">' + esc(cfg.model || "—") + " · "
        + esc(c.engine_version || cfg.engine_version || "—") + " · " + cfgSummary(cfg) + "</div>"
        + '<div class="perf-config-window">' + fmtTs(c.first_seen) + " → " + fmtTs(c.last_seen)
        + (c.note ? " · 备注：" + esc(c.note) : "") + "</div>"
        + "</div>"
        + '<div class="perf-config-actions">'
        + '<button class="btn subtle small" data-edit-name="' + c.id + '" type="button">名称</button>'
        + '<button class="btn subtle small" data-edit-note="' + c.id + '" type="button">备注</button>'
        + "</div></div>";
    });
    box.innerHTML = html;
    box.querySelectorAll("input[data-cmp]").forEach(function (cb) {
      cb.addEventListener("change", function () {
        var id = Number(cb.getAttribute("data-cmp"));
        var at = state.compare.indexOf(id);
        if (cb.checked) {
          if (state.compare.length >= 2) {
            LM.ui.toast("最多对比两份档案", "warning");
            cb.checked = false;
            return;
          }
          state.compare.push(id);
        } else if (at >= 0) {
          state.compare.splice(at, 1);
        }
        renderConfigs();
        renderCompare();
      });
    });
    box.querySelectorAll("button[data-edit-name]").forEach(function (b) {
      b.addEventListener("click", function () { startEdit(Number(b.getAttribute("data-edit-name")), "name"); });
    });
    box.querySelectorAll("button[data-edit-note]").forEach(function (b) {
      b.addEventListener("click", function () { startEdit(Number(b.getAttribute("data-edit-note")), "note"); });
    });
    box.querySelectorAll("[data-edit-save]").forEach(function (b) {
      b.addEventListener("click", function () { saveEdit(Number(b.getAttribute("data-edit-save"))); });
    });
    box.querySelectorAll("[data-edit-cancel]").forEach(function (b) {
      b.addEventListener("click", function () {
        state.editing = null;
        renderConfigs();
      });
    });
    box.querySelectorAll("[data-edit-input]").forEach(function (inp) {
      inp.addEventListener("keydown", function (ev) {
        if (ev.key === "Enter") saveEdit(Number(inp.getAttribute("data-edit-input")));
        if (ev.key === "Escape") { state.editing = null; renderConfigs(); }
      });
      setTimeout(function () { inp.focus(); inp.select(); }, 0);
    });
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

  function renderCompare() {
    var sec = $("perfCompareSection");
    var wrap = $("perfCompareWrap");
    var meta = $("perfCompareMeta");
    if (!sec || !wrap) return;
    if (state.compare.length !== 2) {
      sec.hidden = true;
      wrap.innerHTML = "";
      return;
    }
    var a = null, b = null;
    state.configs.forEach(function (c) {
      if (c.id === state.compare[0]) a = c;
      if (c.id === state.compare[1]) b = c;
    });
    if (!a || !b) { sec.hidden = true; return; }
    sec.hidden = false;
    if (meta) {
      meta.textContent = "A：" + (a.name || "#" + a.id) + " vs B：" + (b.name || "#" + b.id);
    }
    var ca = a.config || {}, cb = b.config || {};
    var rows = "";
    var diffs = 0;
    CFG_LABELS.forEach(function (pair) {
      var k = pair[0];
      var va = ca[k], vb = cb[k];
      var sa = fmtCfgVal(va), sb = fmtCfgVal(vb);
      if (sa === sb) return;
      diffs++;
      rows += "<tr><td>" + esc(pair[1]) + "</td><td>" + esc(sa) + "</td><td>" + esc(sb) + "</td></tr>";
    });
    var html =
      '<div class="perf-subhead">参数差异</div>'
      + '<table class="table-daily"><thead><tr><th>参数</th><th>A</th><th>B</th></tr></thead><tbody>'
      + (rows || '<tr><td colspan="3">两份档案参数完全一致</td></tr>')
      + "</tbody></table>"
      + '<div class="stat-hint">差异参数 ' + diffs + " 项（仅列出值不同者）。</div>";

    /* 1.4.1：性能对比（当前筛选范围内的服务端聚合） */
    var pa = profileStat(a.id), pb = profileStat(b.id);
    html += '<div class="perf-subhead">性能对比（' + esc(rangeLabel()) + "）</div>";
    if (!pa && !pb) {
      html += '<div class="stat-hint">当前筛选范围内无请求数据，无法对比性能。</div>';
    } else {
      var metrics = [
        ["样本数", function (p) { return p ? fmtNum(p.n) : "—"; }],
        ["Decode 均值 tok/s", function (p) { return p ? fmtNum(p.decode_tok_s.mean, 1) : "—"; }],
        ["Decode 中位 tok/s", function (p) { return p ? fmtNum(p.decode_tok_s.median, 1) : "—"; }],
        ["Decode P95 tok/s", function (p) { return p ? fmtNum(p.decode_tok_s.p95, 1) : "—"; }],
        ["首 Token 均值 s", function (p) { return p ? fmtNum(p.first_token_s.mean, 2) : "—"; }],
        ["首 Token P95 s", function (p) { return p ? fmtNum(p.first_token_s.p95, 2) : "—"; }],
        ["排队均值 s", function (p) { return p ? fmtNum(p.queue_s.mean, 2) : "—"; }],
        ["草稿接受率（加权）", function (p) { return p ? fmtPct(p.drafts.rate) : "—"; }],
        ["草稿覆盖率", function (p) { return p ? fmtPct(p.drafts.coverage) : "—"; }],
        ["命中率均值", function (p) { return p ? fmtPct(p.hit_rate.mean) : "—"; }],
        ["输出 Token", function (p) { return p ? fmtNum(p.tokens.output) : "—"; }],
        ["缓存复用率", function (p) { return p ? fmtPct(p.cache_reuse_rate) : "—"; }],
      ];
      var rows2 = "";
      metrics.forEach(function (m) {
        var sa = m[1](pa), sb = m[1](pb);
        var d = "—";
        if (pa && pb && m[0] !== "样本数") {
          d = deltaOf(m[0], pa, pb);
        }
        rows2 += "<tr><td>" + esc(m[0]) + "</td><td>" + esc(sa) + "</td><td>" + esc(sb)
          + "</td><td>" + esc(d) + "</td></tr>";
      });
      html += '<table class="table-daily"><thead><tr><th>指标</th><th>A</th><th>B</th><th>Δ (B vs A)</th></tr></thead><tbody>'
        + rows2 + "</tbody></table>";
    }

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
    }
    notes.push("相关不等于因果：两个窗口的负载、上下文长度与并发可能不同；"
      + "参数对比未控制变量，结论请结合实际压测验证。");
    html += notes.map(function (t) { return '<div class="stat-hint">⚠ ' + esc(t) + "</div>"; }).join("");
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
        case "命中率均值": return p.hit_rate.mean;
        case "输出 Token": return p.tokens.output;
        case "缓存复用率": return p.cache_reuse_rate;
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
      rows += "<tr>"
        + "<td>" + esc(fmtTs(r.start_ts)) + "</td>"
        + "<td>" + esc(profileName(r.profile_id)) + "</td>"
        + "<td>" + esc(fmtDur(r.duration_s)) + "</td>"
        + "<td>" + esc(r.finish || "—") + "</td>"
        + "<td>" + esc(fmtNum(r.prompt_tokens)) + "（新 " + esc(fmtNum(r.prompt_new))
        + " / 缓存 " + esc(fmtNum(r.cached_tokens)) + "）</td>"
        + "<td>" + esc(fmtNum(r.output_tokens)) + "</td>"
        + "<td>" + esc(fmtNum(r.decode_tok_s, 1)) + "</td>"
        + "<td>" + esc(r.first_token_s === null || r.first_token_s === undefined ? "—" : Number(r.first_token_s).toFixed(2) + " s") + "</td>"
        + "<td>" + esc(r.queue_s === null || r.queue_s === undefined ? "—" : Number(r.queue_s).toFixed(2) + " s") + "</td>"
        + "<td>" + esc(r.drafts_offered ? fmtPct(r.drafts_accepted / r.drafts_offered) : "—") + "</td>"
        + "<td>" + esc(fmtPct(r.hit_rate)) + "</td>"
        + "<td>" + esc(reasoningCell(r)) + "</td>"
        + "</tr>";
    });
    wrap.innerHTML =
      '<table class="table-daily"><thead><tr>'
      + "<th>开始时间</th><th>配置</th><th>时长</th><th>结束</th>"
      + "<th>Prompt（新/缓存）</th><th>输出</th><th>Decode tok/s</th>"
      + "<th>首 Token</th><th>排队</th><th>草稿接受</th><th>命中率</th><th>推理质量</th>"
      + "</tr></thead><tbody>" + rows + "</tbody></table>";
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

  /* 1.4.2：配置变更时间线（startup/poll/reconnect/backfill 观测） */
  function renderEvents() {
    var wrap = $("perfEventsWrap");
    var hint = $("perfEventsHint");
    if (!wrap) return;
    if (!state.events.length) {
      wrap.innerHTML = "";
      if (hint) hint.textContent = "暂无配置变更记录——引擎配置指纹变化时自动记录。";
      return;
    }
    var rows = "";
    state.events.forEach(function (e) {
      rows += "<tr>"
        + "<td>" + esc(fmtTs(e.ts, true)) + "</td>"
        + "<td><code>" + esc(String(e.fingerprint || "").slice(0, 12)) + "…</code></td>"
        + "<td>" + esc(e.source || "—") + "</td>"
        + "<td>" + esc(e.profile_id === null || e.profile_id === undefined ? "—" : profileName(e.profile_id)) + "</td>"
        + "<td>" + esc(e.request_count === null || e.request_count === undefined ? "—" : fmtNum(e.request_count)) + "</td>"
        + "</tr>";
    });
    wrap.innerHTML = '<table class="table-daily"><thead><tr>'
      + "<th>时间</th><th>配置指纹</th><th>来源</th><th>对应档案</th><th>回填请求数</th>"
      + "</tr></thead><tbody>" + rows + "</tbody></table>";
    if (hint) {
      hint.textContent = "最多显示 500 条（ts 倒序）；时间线只记录指纹变化，不记录参数内容。";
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
        + "；缓存复用率 " + fmtPct(st.cache_reuse_rate)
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
        tips.push("缓存复用率与 Prefill 速度呈" + corrStrength(cr2.r) + "（r=" + Number(cr2.r).toFixed(3)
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

  function renderReport() {
    var box = $("perfReport");
    if (!box) return;
    var md = buildReport();
    // 极简 Markdown → HTML（标题/列表/表格/行内 code），不引入第三方库
    var html = esc(md)
      .replace(/^### (.*)$/gm, "<h4>$1</h4>")
      .replace(/^## (.*)$/gm, "<h3>$1</h3>")
      .replace(/^# (.*)$/gm, "<h3>$1</h3>")
      .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
      .replace(/^&gt; (.*)$/gm, "<div class=\"stat-hint\">$1</div>")
      .replace(/`([^`]+)`/g, "<code>$1</code>")
      .replace(/^\| (.*) \|$/gm, function (m, inner) {
        // 表格行 → 管道分隔（极简渲染保持可读；导出文件仍是标准 MD 表格）
        return "<div class=\"perf-report-tr\">" + inner.split(" | ").map(function (cell) {
          return /^-+$/.test(cell.trim()) ? null : "<span>" + cell.trim() + "</span>";
        }).filter(Boolean).join(" · ") + "</div>";
      })
      .replace(/^- (.*)$/gm, "<div class=\"perf-report-li\">$1</div>")
      .replace(/\n[ \t]*\n+/g, "\n") // 压缩空行，避免 <br> 串出大段空白
      .replace(/\n/g, "<br>");
    box.innerHTML = html;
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

  function renderAll() {
    renderUnsupported();
    renderStaleNote(); // 1.6 风险2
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
      // 遵守当前时间范围 + 档案筛选（与请求历史一致）；后端 UTF-8 BOM，Excel 直开
      var qs = filterQuery();
      window.location.href = "/api/perf/requests.csv" + (qs ? "?" + qs : "");
      LM.ui.toast("CSV 导出已开始", "success");
    });
  }

  function show() {
    bind();
    refresh();
  }

  /* 请求级筛选变化：重载请求表 + 统计（基线随 stats 一起返回） */
  function reloadFiltered() {
    return Promise.all([loadRequests(true), loadStats()]).then(function () {
      renderRequests();
      renderCompare();
      renderReport();
      renderStaleNote(); // 1.6 风险2：筛选切换后同步失败域提示
    });
  }

  window.LM = window.LM || {};
  // 1.5.0 B4：refreshAuto 供 app.js "perfAuto" poller 调用（不重置分页/筛选）
  // 1.6 风险1：_energyEstimate 导出仅供 check_frontend 单测（纯函数，无 DOM 依赖）
  // 1.6 风险2：_state 导出仅供 check_frontend 行为测试（failedDomains/statsSeq）
  LM.perf = { show: show, refresh: refresh, refreshAuto: refreshAuto, _energyEstimate: energyEstimate, _state: state };
})();
