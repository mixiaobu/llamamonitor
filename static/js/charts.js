/* ============================================================
 TokenMonitor — Charts, 
 ECharts 统一管理：
 - 单一主题对象（dark/light，与 tokens 同步）；
 - 语义颜色集中管理（全应用同一映射）；
 - 懒初始化（UI-013：页面首次可见时 init） + 单一 ResizeObserver
 （UI-007：不再 window resize 双路）；
 - 空态：0 点时统一 EmptyState 覆盖（UI-011）；
 - animation 关闭（监控面板不需要 2s 一次动画）；
 - 主题切换后全量重绘（UI-014）。
 ============================================================ */
(function () {
  "use strict";

  var F = LM.fmt;

  /* ---------- 主题（与 css/tokens.css 保持同一来源值） ---------- */
  var THEMES = {
    dark: {
      axis: "rgba(255,255,255,0.70)",
      axisWeak: "rgba(255,255,255,0.45)",
      split: "rgba(255,255,255,0.07)",
      tooltipBg: "#323232",
      tooltipBorder: "rgba(255,255,255,0.14)",
      text: "#ffffff",
      empty: "rgba(255,255,255,0.45)",
    },
    light: {
      axis: "#5d5d5d",
      axisWeak: "#8a8a8a",
      split: "#e5e5e5",
      tooltipBg: "#ffffff",
      tooltipBorder: "#d1d1d1",
      text: "#1b1b1b",
      empty: "#8a8a8a",
    },
  };

  /* ---------- 语义颜色（全应用唯一映射） ----------
 同一指标在任何页面/任何主题下颜色语义一致（主题内深浅调整）。 */
  var COLORS = {
    dark: {
      prompt: "#4da3ff",
      cached: "#7a8194",
      output: "#4cc38a",
      tpsPrompt: "#4da3ff",
      tpsDecode: "#4cc38a",
      mtp: "#c29fff",
      gpu: ["#4da3ff", "#4cc38a", "#c29fff", "#f7b955", "#ff99a4", "#5fd0d0"],
      power: "#f7b955",
      temp: "#ff99a4",
    },
    light: {
      prompt: "#0067c0",
      cached: "#616161",
      output: "#0f7b0f",
      tpsPrompt: "#0067c0",
      tpsDecode: "#0f7b0f",
      mtp: "#8764b8",
      gpu: ["#0067c0", "#0f7b0f", "#8764b8", "#9d5d00", "#c42b1c", "#007a7a"],
      power: "#9d5d00",
      temp: "#c42b1c",
    },
  };

  var currentTheme = "dark";
  function pal() { return THEMES[currentTheme]; }
  function colors() { return COLORS[currentTheme]; }

  /* ---------- 图表注册表 + 懒初始化 + 单一 ResizeObserver ---------- */
  var instances = {};     
  var observers = new Set();
  var ro = null;
  /* 1.3.9：DPR 跨屏适配状态——ECharts 的 devicePixelRatio 在 init 时固化，
  resize() 不重设 canvas backing store；跨不同缩放显示器拖动/改系统缩放后
  window.devicePixelRatio 变化而 canvas 仍按旧 DPR 光栅化 => 发糊。
  lastOptions 记录每实例最近一次 setOption（re-init 后回放恢复图表）。 */
  var lastDpr = window.devicePixelRatio || 1;
  var lastOptions = {};
  var dprMq = null;
  var dprMqHandler = null;

  /** 给实例包一层 setOption 快照（id -> 最近 option），供 DPR re-init 回放。 */
  function _snapshotWrapper(id, c) {
    if (!c || c.__lmDprWrapped) return c;
    var orig = c.setOption.bind(c);
    c.setOption = function (option, notMerge) {
      lastOptions[id] = { option: option, notMerge: notMerge };
      /* 1.3.9：自愈兜底——matchMedia change 在部分环境（CDP 模拟、某些
      远程桌面/缩放路径）不派发；每次数据 tick 顺带比对 DPR，发现不一致
      立即重建，最迟下一个轮询周期图表恢复清晰。 */
      var dpr = window.devicePixelRatio || 1;
      if (dpr !== lastDpr) {
        _reinitAll(dpr);
        var c2 = instances[id];
        if (c2 && c2 !== c) return c2.setOption(option, notMerge);
      }
      return orig(option, notMerge);
    };
    c.__lmDprWrapped = true;
    return c;
  }

  /** dispose + 按新 DPR 重建全部实例并回放最近 option；再挂新监听。 */
  function _reinitAll(dpr) {
    lastDpr = dpr;
    Object.keys(instances).forEach(function (id) {
      var el = document.getElementById(id);
      var saved = lastOptions[id];
      try { instances[id].dispose(); } catch (e) { /* ignore */ }
      delete instances[id];
      if (!el || typeof echarts === "undefined") return;
      var c = echarts.init(el, null, { devicePixelRatio: dpr });
      _snapshotWrapper(id, c);
      c.setOption({ animation: false, backgroundColor: "transparent" });
      instances[id] = c;
      if (saved) c.setOption(saved.option, saved.notMerge);
    });
    _watchDprChange();  // 为新 DPR 重新挂监听
  }

  /** 监听 DPR 变化：matchMedia("(resolution: Xdppx)") 在当前分辨率不再匹配时
  触发 change。变化后 dispose+按新 DPR re-init 全部实例并回放最近 option，
  再为新 DPR 重新注册监听（递归一次，无环）。 */
  function _watchDprChange() {
    if (typeof window.matchMedia !== "function") return;
    try {
      if (dprMq && dprMqHandler && dprMq.removeEventListener) {
        dprMq.removeEventListener("change", dprMqHandler);
      }
    } catch (e) { /* ignore */ }
    dprMq = window.matchMedia("(resolution: " + lastDpr + "dppx)");
    dprMqHandler = function () {
      var dpr = window.devicePixelRatio || 1;
      if (dpr === lastDpr) return;
      _reinitAll(dpr);
    };
    if (dprMq.addEventListener) dprMq.addEventListener("change", dprMqHandler);
    else if (dprMq.addListener) dprMq.addListener(dprMqHandler);  // Safari <14
  }
  _watchDprChange();

  function ensureObserver() {
    if (ro || typeof ResizeObserver === "undefined") return;
    ro = new ResizeObserver(function (entries) {
      // 仅对已有实例的容器 resize（懒初始化未创建的跳过）
      for (var i = 0; i < entries.length; i++) {
        var id = entries[i].target.getAttribute("data-chart");
        if (instances[id] && entries[i].contentRect.width > 0) {
          instances[id].resize();
        }
      }
    });
  }

  /** 懒初始化：页面可见（容器 >0 宽）时创建实例。返回 instance 或 null。 */
  function chart(id) {
    if (instances[id]) return instances[id];
    if (typeof echarts === "undefined") return null;
    var el = document.getElementById(id);
    if (!el) return null;
    var w = el.clientWidth, h = el.clientHeight;
    if (w <= 0 || h <= 0) return null; // 容器未布局（页面隐藏）-> 延迟到可见
    var c = echarts.init(el, null, { devicePixelRatio: window.devicePixelRatio || 1 });
    _snapshotWrapper(id, c);
    c.setOption({ animation: false, backgroundColor: "transparent" });
    instances[id] = c;
    ensureObserver();
    if (ro) ro.observe(el);
    return c;
  }

  /** 页面可见时调用：初始化缺失的图表 + 全部 resize（navigation.js 调用）。 */
  function ensurePageCharts(ids) {
    ids.forEach(function (id) {
      chart(id);
      if (instances[id]) instances[id].resize();
    });
  }

  /** 主题切换：全部已初始化实例重绘（UI-014 修复）。renderers: {id: fn} */
  function retheme(renderers) {
    Object.keys(renderers).forEach(function (id) {
      if (instances[id]) renderers[id]();
    });
  }

  /** 已初始化实例数（ECharts instance leak 审计用，。 */
  function instanceCount() {
    return Object.keys(instances).length;
  }

  /* ---------- 空态（UI-011）：0 点时覆盖 EmptyState ---------- */
  function setEmpty(containerId, show, title, desc) {
    var box = document.getElementById(containerId);
    if (!box) return;
    if (show) {
      box.classList.add("has-empty");
      var overlay = box.querySelector(".chart-empty-overlay");
      if (overlay) {
        overlay.innerHTML = "";
        //ui.showEmpty 有 dataset.empty 早退守卫——清空后必须复位，
        // 否则在两个不同空态间切换（如"等待数据"→"暂无吞吐数据"）会留下空白 overlay。
        delete overlay.dataset.empty;
        LM.ui.showEmpty(overlay, { icon: "emptyChart", title: title || "暂无数据", desc: desc || "" });
      }
    } else {
      box.classList.remove("has-empty");
    }
  }

  /* ---------- 单点数据可见性（BUG-E 1 点必须显示点） ----------
 ECharts 默认 showSymbol=false 时，单点折线不可见。
 非空值 <=1 时强制显示 symbol。 */
  function nonNullCount(values) {
    var n = 0;
    for (var i = 0; i < (values || []).length; i++) if (values[i] != null) n++;
    return n;
  }
  function singlePointOpts(n) {
    return n <= 1
      ? { showSymbol: true, symbolSize: 6 }
      : { showSymbol: false };
  }

  /* ---------- Mobile 检测（Round-8：图表 mobile 专用配置） ----------
  与 CSS 断点一致：≤760px 竖屏，或手机横屏（宽 >760 但高 ≤480）。
  每次调用实时读 matchMedia，横竖屏 / 旋转后图表重绘时自动跟随
  （§242/§243 orientation resize）。 */
  function isMobile() {
    try {
      var m = window.matchMedia;
      if (!m) return false;
      return m("(max-width: 760px)").matches ||
        m("(orientation: landscape) and (max-height: 480px)").matches;
    } catch (e) { return false; }
  }

  /* ---------- 通用 tooltip 样式 ----------
  Round-8 §95：confine:true——tooltip 被限制在图表容器内，
  触屏点按靠近右缘/底缘的系列时不会超出屏幕被裁切。
  桌面同样受益（tooltip 不漂出图卡），无副作用。 */
  function baseTooltip() {
    var p = pal();
    return {
      backgroundColor: p.tooltipBg,
      borderColor: p.tooltipBorder,
      borderWidth: 1,
      padding: [8, 12],
      confine: true,
      textStyle: { color: p.text, fontSize: 12, fontFamily: "Segoe UI Variable Text, Segoe UI, sans-serif" },
      extraCssText: "border-radius:6px;box-shadow:0 4px 12px rgba(0,0,0,.25);max-width:280px;",
    };
  }

  /* 1.1.3：bar 宽度按数据点数分档（spec §44-46：1 天 40-64 / 7 天 28-48 /
     30 天 10-24 / 长历史更细）。避免 1 天 bar 占满、30 天 bar 挤成一团。 */
  function barWidthFor(count) {
    if (count <= 2) return 48;
    if (count <= 7) return 32;
    if (count <= 31) return 18;
    return 12;
  }

  /* 1.1.3：token 值 tooltip 双显——compact + 完整千分位（spec §48：
     "1.94M (1,942,381)"），避免大数只有缩写。 */
  function tokenTooltipValue(v) {
    if (v == null) return "--";
    return F.formatTokenCount(v) + " (" + F.formatTokenCountFull(v) + ")";
  }

  function baseAxisLabel(p, extra) {
    var l = { color: p.axisWeak, fontSize: 11 };
    if (extra) for (var k in extra) l[k] = extra[k];
    return l;
  }

  /* 移动端：时间/日期轴防挤压——窄容器自动缩短标签 + 抽稀，
 不再全部挤成一团。time 轴用 minInterval（ECharts 自动按间隔抽稀）。 */
  function _chartWidth(containerId) {
    var dom = typeof document !== "undefined" ? document.getElementById(containerId) : null;
    return dom ? Math.round(dom.getBoundingClientRect().width) : 800;
  }
  function timeAxisLabel(p, containerId, extra) {
    var l = baseAxisLabel(p, extra);
    var w = _chartWidth(containerId);
    if (w < 640) {
      // 窄屏：只留 HH:MM + 抽稀。
      // Round-8 §88-89：抽稀密度按数据实际跨度算——目标 ≤4~5 个时间标签，
      // interval 取"≥ span/4"的 nice 档位（1m/2m/5m/15m/30m/2h/4h/6h/12h/1d/2d），
      // 不再固定 20 分钟：15 分钟窗口给 5 分钟档，24 小时窗口给 6 小时档。
      var interval = 20 * 60 * 1000;
      var span = extra && extra.spanMs;
      if (span > 0) {
        var raw = span / 4;
        var nice = [60e3, 2 * 60e3, 5 * 60e3, 15 * 60e3, 30 * 60e3,
          2 * 3600e3, 4 * 3600e3, 6 * 3600e3, 12 * 3600e3, 864e5, 2 * 864e5];
        interval = nice[nice.length - 1];
        for (var i = 0; i < nice.length; i++) { if (nice[i] >= raw) { interval = nice[i]; break; } }
      }
      l.formatter = function (v) { return F.formatHM(v / 1000); };
      l.minInterval = interval;
      l.hideOverlap = true;
      l.margin = 8;
    }
    return l;
  }
  /* points 时间跨度（ms；乱序安全，取 min/max）。供 timeAxisLabel 抽稀。 */
  function _pointsSpan(points) {
    var min = Infinity, max = -Infinity;
    (points || []).forEach(function (s) {
      var t = s.timestamp;
      if (t == null) return;
      if (t < min) min = t;
      if (t > max) max = t;
    });
    return (isFinite(min) && isFinite(max)) ? (max - min) * 1000 : 0;
  }
  function categoryDateAxisLabel(p, containerId, rowCount) {
    var l = baseAxisLabel(p);
    var w = _chartWidth(containerId);
    // 窄屏：日期 "2026-07-18" → "07-18"（省一半宽度），按容器宽抽稀
    if (w < 640) {
      l.formatter = function (s) {
        s = String(s);
        return s.length > 8 ? s.slice(5) : s;
      };
      var fit = Math.max(1, Math.floor(w / 40)); // 每个 MM-DD 标签约 36px
      l.interval = Math.max(0, Math.ceil(rowCount / fit) - 1);
      l.hideOverlap = true;
      l.margin = 8;
    }
    return l;
  }

  /* Round-8 §86-87/§206-207：legend 策略。
  手机：legend 放顶部、允许换行（不横滚溢出屏幕）、字号 11；
  条目 ≤4 时 plain 自然换行；>4 用 scroll（ECharts 内置横滑，不溢出）。
  桌面保持原样（右上 inline 单行）。返回可直接赋给 option.legend 的对象。 */
  function mobileLegend(p, data, opts) {
    opts = opts || {};
    var base = {
      data: data,
      textStyle: { color: p.axis, fontSize: 11 },
      icon: "rect", itemWidth: 10, itemHeight: 10, itemGap: 10,
    };
    if (opts.show === false) return { show: false };
    if (!isMobile()) {
      base.top = 0;
      base.right = 0;
      base.itemGap = 14;
      base.fontSize = 12;
      return base;
    }
    if (data.length > 4) { base.type = "scroll"; }
    base.top = 0;
    base.left = 0;
    base.align = "left";
    return base;
  }

  /* Round-8 §100-101：dataZoom 策略。
  桌面：长范围（>31 天）inside + slider（可精确拖选）。
  手机：只 inside（双指/单指在图内平移缩放），不出占竖向空间的 slider。
  返回数组（可直接赋给 option.dataZoom）或 null（不需 zoom）。 */
  function longRangeDataZoom(count) {
    if (!count || count <= 31) return null;
    if (isMobile()) return [{ type: "inside", start: 0, end: 100, zoomOnMouseWheel: false, moveOnMouseMove: false }];
    return [
      { type: "inside", start: 0, end: 100 },
      { type: "slider", height: 14, bottom: 2, borderColor: "transparent", backgroundColor: "transparent" },
    ];
  }

  /* ================================================================
 图表 1：Daily Token Usage（Stacked Bar：输入 / 缓存复用 / 输出）
 适度圆角、tooltip 含总量行。mode="compute" 时仅画输入/输出两段
 （1.7 任务书 :75"全部 / 仅计算"，缓存复用率高时避免掩盖输出量变化）。
 rows: /api/daily 行（date, prompt_tokens, cached_tokens, output_tokens, logical_tokens...）
 ================================================================ */
  function renderUsageChart(containerId, id, rows, mode) {
    var c = chart(id);
    if (!c) return;
    var p = pal(), col = colors();
    var computeOnly = mode === "compute";
    var hasData = rows && rows.length > 0;
    setEmpty(containerId, !hasData, "暂无历史",
      "TokenMonitor 将在采集指标时开始建立用量历史。");
    if (!hasData) return;
    var bw = barWidthFor(rows.length);
    c.setOption({
      animation: false,
      tooltip: Object.assign(baseTooltip(), {
        trigger: "axis",
        axisPointer: { type: "shadow" },
        formatter: function (params) {
          var date = params[0] ? params[0].axisValue : "";
          var lines = "<div style='font-weight:600;margin-bottom:4px'>" + date + "</div>";
          // 1.6 阶段三（任务书：缺失数据不能直接填充为 0）：范围内无采集的日期
          // 由 expandDailyRowsToRange 补 _missing 占位行——显示「未采集数据」而非 0；
          // 有采集但用量为 0 的日期保留 0 值（两者语义不同）。占位行值为 0
          // （保证 axis tooltip 触发），语义靠标记区分而非数值。
          var day = null;
          for (var i = 0; i < rows.length; i++) if (rows[i].date === date) { day = rows[i]; break; }
          var missing = !!(day && day._missing);
          (params || []).forEach(function (it) {
            lines += "<div style='display:flex;justify-content:space-between;gap:16px'>" +
              "<span>" + it.marker + it.seriesName + "</span><span style='font-variant-numeric:tabular-nums'>" +
              (missing ? "--" : tokenTooltipValue(it.value)) + "</span></div>";
          });
          if (missing) {
            lines += "<div style='color:" + p.axisWeak + ";margin-top:4px'>未采集数据</div>";
            return lines;
          }
          // 总量行：all 口径=Token 总量；compute 口径=实际计算 Token（1.7 任务书 :75）
          var logicalTotal = day ? (day.logical_tokens != null ? day.logical_tokens :
            (day.prompt_tokens || 0) + (day.cached_tokens || 0) + (day.output_tokens || 0)) : null;
          var computeTotal = day ? (day.compute_tokens != null ? day.compute_tokens :
            (day.prompt_tokens || 0) + (day.output_tokens || 0)) : null;
          lines += "<div style='display:flex;justify-content:space-between;gap:16px;border-top:1px solid " + p.split +
            ";margin-top:4px;padding-top:4px'><span>" + (computeOnly ? "实际计算 Token" : "Token 总量") +
            "</span><span style='font-variant-numeric:tabular-nums'>" +
            F.formatTokenCount(computeOnly ? computeTotal : logicalTotal) + "</span></div>";
          return lines;
        },
      }),
      legend: mobileLegend(p, computeOnly ? ["输入 Token", "输出 Token"]
        : ["输入 Token", "缓存复用 Token", "输出 Token"]),
      // 长范围（>31 天，如"本月/全部"）启用 dataZoom。
      // Round-8 §100-101：手机 only inside（不出占空间的 slider）。
      dataZoom: longRangeDataZoom(rows.length),
      grid: { left: 8, right: 8, top: 32, bottom: isMobile() ? 4 : (rows.length > 31 ? 24 : 4), containLabel: true },
      xAxis: {
        type: "category",
        data: rows.map(function (r) { return r.date; }),
        axisLabel: categoryDateAxisLabel(p, id, rows.length),
        axisLine: { lineStyle: { color: p.split } },
        axisTick: { show: false },
      },
      yAxis: {
        type: "value",
        axisLabel: baseAxisLabel(p, { formatter: function (v) { return F.formatTokenCount(v); } }),
        splitLine: { lineStyle: { color: p.split } },
      },
      series: computeOnly ? [
        {
          name: "输入 Token", type: "bar", stack: "tok", barMaxWidth: bw,
          itemStyle: { color: col.prompt, borderRadius: [0, 0, 0, 0] },
          emphasis: { focus: "series" },
          // 1.6 阶段三：_missing 占位日 → 0 值（柱高 0 视觉等同不画柱；时间轴占位，
          // tooltip 由 _missing 标记显示「未采集数据」）
          data: rows.map(function (r) { return r._missing ? 0 : r.prompt_tokens; }),
        },
        {
          name: "输出 Token", type: "bar", stack: "tok", barMaxWidth: bw,
          itemStyle: { color: col.output, borderRadius: [3, 3, 0, 0] },
          emphasis: { focus: "series" },
          data: rows.map(function (r) { return r._missing ? 0 : r.output_tokens; }),
        },
      ] : [
        {
          name: "输入 Token", type: "bar", stack: "tok", barMaxWidth: bw,
          itemStyle: { color: col.prompt, borderRadius: [0, 0, 0, 0] },
          emphasis: { focus: "series" },
          data: rows.map(function (r) { return r._missing ? 0 : r.prompt_tokens; }),
        },
        {
          name: "缓存复用 Token", type: "bar", stack: "tok", barMaxWidth: bw,
          itemStyle: { color: col.cached },
          emphasis: { focus: "series" },
          data: rows.map(function (r) { return r._missing ? 0 : r.cached_tokens; }),
        },
        {
          name: "输出 Token", type: "bar", stack: "tok", barMaxWidth: bw,
          itemStyle: { color: col.output, borderRadius: [3, 3, 0, 0] },
          emphasis: { focus: "series" },
          data: rows.map(function (r) { return r._missing ? 0 : r.output_tokens; }),
        },
      ],
    }, true);
  }
  /* ================================================================
  图表 1b：今天逐小时 Token 趋势（1.1.4 Round 4）
  stacked bar：输入 / 缓存复用 / 输出，x 轴 0-23 时。mode="compute" 时
  仅画输入/输出两段（1.7 任务书 :75，与日档同口径）。
  只画有样本的小时（后端返回的 hours 数组），缺失小时不插 0。 */
  function renderUsageHourlyChart(containerId, id, payload, mode) {
    var c = chart(id);
    if (!c) return;
    var p = pal(), col = colors();
    var computeOnly = mode === "compute";
    var hours = (payload && payload.hours) || [];
    var hasData = hours.length > 0;
    setEmpty(containerId, !hasData, "暂无逐小时数据",
      "采集后自动生成今天逐小时曲线。");
    if (!hasData) return;
    // 1.6 阶段三（任务书：时间轴完整体现所选范围）：小时轴扩为 0–23 全天，
    // 无样本小时补 null 占位（不画柱）——缺失小时不再因压缩而视觉相邻；
    // tooltip 对全空小时显示「未采集数据」而非 0。
    var _byHour = {};
    hours.forEach(function (h) { _byHour[h.hour] = h; });
    var full = [];
    for (var _h = 0; _h < 24; _h++) {
      // 占位小时值用 0 而非 null：ECharts axis tooltip 在全 null 数据点不触发，
      // 0 值柱高为 0（视觉等同不画柱），tooltip 由 _missing 标记区分语义。
      full.push(_byHour[_h] || { hour: _h, _missing: true,
        prompt_tokens: 0, cached_tokens: 0, output_tokens: 0 });
    }
    var hourLabel = function (h) { return (h < 10 ? "0" : "") + h + ":00"; };
    var _rowByLabel = {};
    full.forEach(function (h) { _rowByLabel[hourLabel(h.hour)] = h; });
    var bw = barWidthFor(full.length);
    c.setOption({
      animation: false,
      tooltip: Object.assign(baseTooltip(), {
        trigger: "axis",
        axisPointer: { type: "shadow" },
        formatter: function (params) {
          var label = params[0] ? params[0].axisValue : "";
          var lines = "<div style='font-weight:600;margin-bottom:4px'>" + label + "</div>";
          // 1.6 阶段三：无样本小时（_missing 占位）显示「未采集数据」而非 0——
          // 占位行值为 0（保证 axis tooltip 触发），语义靠标记区分而非数值。
          var _row = _rowByLabel[label];
          var missing = !!(_row && _row._missing);
          var total = 0;
          (params || []).forEach(function (it) {
            if (it.value != null) total += it.value;
            lines += "<div style='display:flex;justify-content:space-between;gap:16px'>" +
              "<span>" + it.marker + it.seriesName + "</span><span style='font-variant-numeric:tabular-nums'>" +
              (missing ? "--" : tokenTooltipValue(it.value)) + "</span></div>";
          });
          if (missing) {
            lines += "<div style='color:" + p.axisWeak + ";margin-top:4px'>未采集数据</div>";
            return lines;
          }
          lines += "<div style='display:flex;justify-content:space-between;gap:16px;border-top:1px solid " + p.split +
            ";margin-top:4px;padding-top:4px'><span>" + (computeOnly ? "实际计算 Token" : "Token 总量") +
            "</span><span style='font-variant-numeric:tabular-nums'>" +
            F.formatTokenCount(total) + "</span></div>";
          return lines;
        },
      }),
      legend: mobileLegend(p, computeOnly ? ["输入 Token", "输出 Token"]
        : ["输入 Token", "缓存复用 Token", "输出 Token"]),
      grid: { left: 8, right: 8, top: 32, bottom: 4, containLabel: true },
      xAxis: {
        type: "category",
        data: full.map(function (h) { return hourLabel(h.hour); }),
        axisLabel: categoryDateAxisLabel(p, id, full.length),
        axisLine: { lineStyle: { color: p.split } },
        axisTick: { show: false },
      },
      yAxis: {
        type: "value",
        axisLabel: baseAxisLabel(p, { formatter: function (v) { return F.formatTokenCount(v); } }),
        splitLine: { lineStyle: { color: p.split } },
      },
      series: computeOnly ? [
        { name: "输入 Token", type: "bar", stack: "tok", barMaxWidth: bw,
          itemStyle: { color: col.prompt }, emphasis: { focus: "series" },
          data: full.map(function (h) { return h.prompt_tokens; }) },
        { name: "输出 Token", type: "bar", stack: "tok", barMaxWidth: bw,
          itemStyle: { color: col.output, borderRadius: [3, 3, 0, 0] }, emphasis: { focus: "series" },
          data: full.map(function (h) { return h.output_tokens; }) },
      ] : [
        { name: "输入 Token", type: "bar", stack: "tok", barMaxWidth: bw,
          itemStyle: { color: col.prompt }, emphasis: { focus: "series" },
          data: full.map(function (h) { return h.prompt_tokens; }) },
        { name: "缓存复用 Token", type: "bar", stack: "tok", barMaxWidth: bw,
          itemStyle: { color: col.cached }, emphasis: { focus: "series" },
          data: full.map(function (h) { return h.cached_tokens; }) },
        { name: "输出 Token", type: "bar", stack: "tok", barMaxWidth: bw,
          itemStyle: { color: col.output, borderRadius: [3, 3, 0, 0] }, emphasis: { focus: "series" },
          data: full.map(function (h) { return h.output_tokens; }) },
      ],
    }, true);
  }


  /* ================================================================
 图表 2：TPS 实时曲线（固定 60 分钟窗口）
 2px 线、默认无 symbol、hover 显示 point。
 samples: /api/live samples（timestamp, prompt_tps, decode_tps）
 ================================================================ */
  /* 采集缺口判定（Round 5 §44-§45）：相邻样本间隔 > pollInterval*3 -> 明显断点，
     必须在图中断线（connectNulls=false），绝不把 Idle/Gap 连成斜线。
     返回 Set（下标 i 处需要在其前插一个 null 断点）。
     1.6.0 问题2：精确边界模式——后端降采样时桶距 = bucket×poll 恒超
     poll×3 阈值，启发式会把每个连接点都判成断点（10800→1800 曾产
     1799 假断线）。后端已在原始层识别真实缺口并返回边界对
     gaps=[[ts_before,ts_after],...]，此处按输出点精确匹配，不再用间隔猜。
     1.6.0 RC三节：只要后端给了 gaps 键就走精确模式（与 downsampled 标志
     无关）——/api/throughput 直通路径也返回真实 gaps（局部节奏豁免），
     混合节奏（120×10s+600×2s）不再被启发式误判 120 处断连；无 gaps 键
     的旧路径（/api/live 等）保留间隔启发式（向后兼容）。 */
  function _gapBreaks(pts, pollIntervalSec, gaps, downsampled) {
    var breaks = {};
    if (!pts || pts.length < 2) return breaks;
    if (Array.isArray(gaps)) {
      var set = {};
      for (var g = 0; g < gaps.length; g++) {
        set[gaps[g][0] + "|" + gaps[g][1]] = true;
      }
      for (var j = 1; j < pts.length; j++) {
        if (set[pts[j - 1].timestamp + "|" + pts[j].timestamp]) breaks[j] = true;
      }
      return breaks;
    }
    var thresh = (pollIntervalSec || 2) * 3;
    for (var i = 1; i < pts.length; i++) {
      var gap = pts[i].timestamp - pts[i - 1].timestamp;
      if (gap > thresh) breaks[i] = true;
    }
    return breaks;
  }

  /* 1.6.0 问题3：请求代次守卫工厂——时间窗口快速切换（如概览 5→15→60 分钟）
     时在途旧响应可能后到，若直接落地会把新选择覆盖回旧窗口数据。每张图
     一个守卫：发请求前 seq = guard.next()；响应落地时 guard.isCurrent(seq)
     为 false 即丢弃。无需 AbortController：请求照常完成，过期结果不应用
     （幂等安全，且覆盖轮询与手动刷新并发）。 */
  function createReqGuard() {
    var cur = 0;
    return {
      next: function () { cur += 1; return cur; },
      isCurrent: function (seq) { return seq === cur; },
    };
  }

  /* 1.6 阶段一·修复4：孤立点 = 同系列前后邻皆 null 的实值点（含 gap 断点
     拆分出的单点段）。线在孤立点处没有相邻线段可画，showSymbol=false 时
     完全不可见——用同名散点系列叠加保证可见（确定性渲染，不依赖 ECharts
     对 per-item symbol 的行为差异）。 */
  function _isolatedPoints(data) {
    var iso = [];
    for (var i = 0; i < data.length; i++) {
      if (data[i][1] == null) continue;
      var prev = i > 0 ? data[i - 1][1] : null;
      var next = i < data.length - 1 ? data[i + 1][1] : null;
      if (prev == null && next == null) iso.push(data[i]);
    }
    return iso;
  }

  function renderTpsChart(containerId, id, samples, opts) {
    var c = chart(id);
    if (!c) return;
    opts = opts || {};
    var p = pal(), col = colors();
    var pts = samples || [];
    // 空态（§58）：无有效吞吐样本（prompt/decode 均 null）-> 统一空态，不留空网格。
    // 真实 0 TPS（tps===0）是有效 Idle 样本，仍画 0（§42）。
    var actPts = pts.filter(function (s) {
      return s.prompt_tps != null || s.decode_tps != null;
    });
    if (actPts.length === 0) {
      setEmpty(containerId, true, "暂无推理吞吐数据", "");
      return;
    }
    setEmpty(containerId, false);
    var breaks = _gapBreaks(pts, opts.pollIntervalSec, opts.gaps, opts.downsampled);
    // 系列数据：缺口处插 [ts,null]（connectNulls=false -> 断线；
    // 同一 ts 的 null→实值段不连线，避免竖直假线）
    function buildData(field) {
      var data = [];
      for (var i = 0; i < pts.length; i++) {
        var ts = Math.round(pts[i].timestamp * 1000);
        if (breaks[i]) data.push([ts, null]);
        data.push([ts, pts[i][field] == null ? null : Number(pts[i][field])]);
      }
      return data;
    }
    function scatterSeries(name, field, color, yIdx) {
      var iso = _isolatedPoints(buildData(field));
      if (!iso.length) return null;
      return {
        name: name, type: "scatter",
        yAxisIndex: yIdx || 0,
        symbol: "circle", symbolSize: 7,
        itemStyle: { color: color },
        z: 5,
        data: iso,
      };
    }
    function series(name, field, color, yIdx) {
      var data = buildData(field);
      // 单点（含 gap 拆分后的单点段）必须显示 symbol（§59）
      // 1.6 阶段一·修复4：按系列独立判断——共用 actPts（任一通道非 null）
      // 会让"Prompt 1 点 + Decode 59 点"时两条线都隐藏 symbol
      var fvals = data.filter(function (d) { return d[1] != null; }).length;
      return {
        name: name, type: "line",
        yAxisIndex: yIdx || 0,
        symbol: "circle", symbolSize: 5,
        showSymbol: fvals <= 7,
        emphasis: { focus: "series" },
        lineStyle: { width: 2, color: color },
        itemStyle: { color: color },
        connectNulls: false,
        data: data,
      };
    }
    // tooltip（§56）：时间 + 两路 TPS + 当时 requests（历史存在则显示）
    var tsIndex = {};
    pts.forEach(function (s) { tsIndex[s.timestamp] = s; });
    c.setOption({
      animation: false,
      tooltip: Object.assign(baseTooltip(), {
        trigger: "axis",
        formatter: function (params) {
          if (!params || !params.length) return "";
          // 修复4：孤立点散点系列与同名线系列同刻重复——行渲染只取线系列
          var rows = params.filter(function (it) { return it.seriesType !== "scatter"; });
          var ts0 = Math.round(params[0].value[0] / 1000);
          var src = tsIndex[ts0] || {};
          var head = "<div style='font-weight:600;margin-bottom:4px'>" + F.formatHM(ts0) + "</div>";
          var lines = head;
          rows.forEach(function (it) {
            lines += "<div style='display:flex;justify-content:space-between;gap:16px'>" +
              "<span>" + it.marker + it.seriesName + "</span><span style='font-variant-numeric:tabular-nums'>" +
              (it.value[1] == null ? "--" : F.formatTps(it.value[1]) + " tok/s") + "</span></div>";
          });
          if (src.requests_processing != null) {
            lines += "<div style='display:flex;justify-content:space-between;gap:16px;border-top:1px solid " + p.split +
              ";margin-top:4px;padding-top:4px'><span>处理中请求</span><span style='font-variant-numeric:tabular-nums'>" +
              src.requests_processing + "</span></div>";
          }
          return lines;
        },
      }),
      // 1.6 阶段三：生成速度优先——图例序 Decode 在前（renderTpsChart 仅概览使用）
      legend: mobileLegend(p, ["Decode TPS", "Prompt TPS"]),
      grid: { left: 8, right: 8, top: 32, bottom: 4, containLabel: true },
      xAxis: _gpuTimeAxis(p, id, pts),  // TPS 60 分钟窗口：span 自适应抽稀（~4 标签）
      // 1.6.0 三节「共轴压扁」：Prompt（数百~数千）与 Decode（数十~数百）原
      // 共享单 Y 轴，同窗双通道时 Decode 被压底无法读变化。现双 Y 轴：
      // 左轴 Decode（主）、右轴 Prompt，各自自动缩放 +15% headroom（§53-§54
      // 不固定硬上限不变）；网格线只由左轴绘制，右轴仅刻度。
      yAxis: [
        {
          type: "value",
          max: function (v) { return v && v.max ? Math.ceil(v.max * 1.15) : undefined; },
          // 1.3.7 P3：轴刻度用整数千分位（3,000 而非 3000.0）；tooltip 保留 1 位小数
          axisLabel: baseAxisLabel(p, { formatter: function (v) { return F.formatInt(v); } }),
          splitLine: { lineStyle: { color: p.split } },
        },
        {
          type: "value",
          max: function (v) { return v && v.max ? Math.ceil(v.max * 1.15) : undefined; },
          axisLabel: baseAxisLabel(p, { formatter: function (v) { return F.formatInt(v); } }),
          splitLine: { show: false },
        },
      ],
      series: [
        series("Decode TPS", "decode_tps", col.tpsDecode, 0),
        series("Prompt TPS", "prompt_tps", col.tpsPrompt, 1),
      ].concat([
        scatterSeries("Decode TPS", "decode_tps", col.tpsDecode, 0),
        scatterSeries("Prompt TPS", "prompt_tps", col.tpsPrompt, 1),
      ].filter(Boolean)),
    }, true);
  }

  /* ================================================================
  1.6 阶段五（性能页吞吐双图）：Prompt/Decode 各占一个独立 Y 轴的图，
  共享时间轴（axisPointer link 十字线同步）——Prompt（数百~数千）与
  Decode（数十~数百）共用单 Y 轴时 Decode 曲线被压底无法读变化；
  双轴各自自动缩放 +15% headroom。数据与 renderTpsChart 同源
  （/api/throughput samples），缺口断线/单点 symbol/tooltip 口径一致。
  tooltip 从 tsIndex 直取双通道值（不依赖悬停 grid 的 params，
  跨 grid 悬停也完整显示两路）。
  ================================================================ */
  function renderDualTpsChart(containerId, id, samples, opts) {
    var c = chart(id);
    if (!c) return;
    opts = opts || {};
    var p = pal(), col = colors();
    var pts = samples || [];
    var actPts = pts.filter(function (s) {
      return s.prompt_tps != null || s.decode_tps != null;
    });
    if (actPts.length === 0) {
      setEmpty(containerId, true, "暂无推理吞吐数据", "");
      return;
    }
    setEmpty(containerId, false);
    var breaks = _gapBreaks(pts, opts.pollIntervalSec, opts.gaps, opts.downsampled);
    function seriesData(field) {
      var data = [];
      for (var i = 0; i < pts.length; i++) {
        var ts = Math.round(pts[i].timestamp * 1000);
        if (breaks[i]) data.push([ts, null]);
        data.push([ts, pts[i][field] == null ? null : Number(pts[i][field])]);
      }
      return data;
    }
    function mkSeries(name, field, color, xIdx, yIdx) {
      var data = seriesData(field);
      // 1.6 阶段一·修复4：按系列独立判断（与 renderTpsChart 同规则）
      var fvals = data.filter(function (d) { return d[1] != null; }).length;
      return {
        name: name, type: "line",
        xAxisIndex: xIdx, yAxisIndex: yIdx,
        symbol: "circle", symbolSize: 5,
        showSymbol: fvals <= 7,
        emphasis: { focus: "series" },
        lineStyle: { width: 2, color: color },
        itemStyle: { color: color },
        connectNulls: false,
        data: data,
      };
    }
    function mkScatter(name, field, color, xIdx, yIdx) {
      var iso = _isolatedPoints(seriesData(field));
      if (!iso.length) return null;
      return {
        name: name, type: "scatter",
        xAxisIndex: xIdx, yAxisIndex: yIdx,
        symbol: "circle", symbolSize: 7,
        itemStyle: { color: color },
        z: 5,
        data: iso,
      };
    }
    var tsIndex = {};
    pts.forEach(function (s) { tsIndex[s.timestamp] = s; });
    function dot(color) {
      return "<span style='display:inline-block;width:8px;height:8px;border-radius:50%;background:" +
        color + ";margin-right:6px'></span>";
    }
    function tpsRow(marker, name, val) {
      return "<div style='display:flex;justify-content:space-between;gap:16px'>" +
        "<span>" + marker + name + "</span><span style='font-variant-numeric:tabular-nums'>" +
        (val == null ? "--" : F.formatTps(val) + " tok/s") + "</span></div>";
    }
    function dualTooltip(params) {
      if (!params || !params.length) return "";
      var ts0 = Math.round(((params[0] && params[0].value) ? params[0].value[0] : 0) / 1000);
      var src = tsIndex[ts0] || {};
      var lines = "<div style='font-weight:600;margin-bottom:4px'>" + F.formatHM(ts0) + "</div>";
      lines += tpsRow(dot(col.tpsPrompt), "Prompt TPS", src.prompt_tps);
      lines += tpsRow(dot(col.tpsDecode), "Decode TPS", src.decode_tps);
      if (src.requests_processing != null) {
        lines += "<div style='display:flex;justify-content:space-between;gap:16px;border-top:1px solid " + p.split +
          ";margin-top:4px;padding-top:4px'><span>处理中请求</span><span style='font-variant-numeric:tabular-nums'>" +
          src.requests_processing + "</span></div>";
      }
      return lines;
    }
    function dualY(name) {
      return {
        type: "value", name: name,
        nameTextStyle: { color: p.axis, fontSize: 10, align: "left" },
        // Y 轴自动缩放 + ~15% headroom（与 renderTpsChart 同规则）
        max: function (v) { return v && v.max ? Math.ceil(v.max * 1.15) : undefined; },
        axisLabel: baseAxisLabel(p, { formatter: function (v) { return F.formatInt(v); } }),
        splitLine: { lineStyle: { color: p.split } },
      };
    }
    var xTop = _gpuTimeAxis(p, id, pts);
    xTop.gridIndex = 0;
    // 时间标签只在下图显示（上图省出绘图高度）
    xTop.axisLabel = Object.assign({}, xTop.axisLabel, { show: false });
    var xBottom = _gpuTimeAxis(p, id, pts);
    xBottom.gridIndex = 1;
    /* 1.6 阶段四·局部空态：一侧在窗口内完全无采样时，在对应 grid 中心
       放占位文字（旧行为：整图空白或仅另一侧有数据，无法区分「本侧无
       采样」与「采集中断」——中断由 _gapBreaks 断线表达）。 */
    var _pv = pts.filter(function (s) { return s.prompt_tps != null; }).length;
    var _dv = pts.filter(function (s) { return s.decode_tps != null; }).length;
    var _emptyTxt = [];
    if (_pv === 0) _emptyTxt.push({ type: "text", left: "center", top: "26%", silent: true,
      style: { text: "该窗口无 Prompt 采样", fill: p.axis, fontSize: 11 } });
    if (_dv === 0) _emptyTxt.push({ type: "text", left: "center", top: "76%", silent: true,
      style: { text: "该窗口无 Decode 采样", fill: p.axis, fontSize: 11 } });
    c.setOption({
      animation: false,
      axisPointer: { link: [{ xAxisIndex: "all" }] },
      tooltip: Object.assign(baseTooltip(), { trigger: "axis", formatter: dualTooltip }),
      legend: mobileLegend(p, ["Prompt TPS", "Decode TPS"]),
      grid: [
        // 1.6 阶段四·双图间距：旧 42%/56% 仅 ~9px 间隙，下图「Decode
        // tok/s」轴名与上图散点重叠；放宽到 40%/58%（~20px 间隙）
        { left: 8, right: 8, top: 30, height: "40%", containLabel: true },
        { left: 8, right: 8, top: "58%", bottom: 4, containLabel: true },
      ],
      xAxis: [xTop, xBottom],
      graphic: _emptyTxt,
      yAxis: [
        Object.assign(dualY("Prompt tok/s"), { gridIndex: 0 }),
        // 1.6 阶段四：下图轴名 nameGap 拉负 → 「Decode tok/s」沉入下图
        // 绘图区顶部，不再浮在两图间隙与上图散点/底标同行（默认 15 时
        // 轴名底距上图底边仅 ~6px，低值散点仍会压字）
        Object.assign(dualY("Decode tok/s"), { gridIndex: 1, nameGap: -8 }),
      ],
      series: [
        mkSeries("Prompt TPS", "prompt_tps", col.tpsPrompt, 0, 0),
        mkSeries("Decode TPS", "decode_tps", col.tpsDecode, 1, 1),
      ].concat([
        mkScatter("Prompt TPS", "prompt_tps", col.tpsPrompt, 0, 0),
        mkScatter("Decode TPS", "decode_tps", col.tpsDecode, 1, 1),
      ].filter(Boolean)),
    }, true);
  }

  /* 1.7 Iris：并发趋势（处理中 / 等待请求）——与吞吐图同源采样
     （/api/throughput samples 的 requests_processing / requests_deferred），
     单 Y 轴（整数请求数）。缺数据不外推：gap 断点插 null + connectNulls=false；
     孤立点散点叠加与 renderDualTpsChart 同规则（1.6 阶段一·修复4）。 */
  function renderConcurrencyChart(containerId, id, samples, opts) {
    var c = chart(id);
    if (!c) return;
    opts = opts || {};
    var p = pal(), col = colors();
    var pts = samples || [];
    var actPts = pts.filter(function (s) {
      return s.requests_processing != null || s.requests_deferred != null;
    });
    if (actPts.length === 0) {
      setEmpty(containerId, true, "暂无并发采样", "");
      return;
    }
    setEmpty(containerId, false);
    var breaks = _gapBreaks(pts, opts.pollIntervalSec, opts.gaps, opts.downsampled);
    function seriesData(field) {
      var data = [];
      for (var i = 0; i < pts.length; i++) {
        var ts = Math.round(pts[i].timestamp * 1000);
        if (breaks[i]) data.push([ts, null]);
        data.push([ts, pts[i][field] == null ? null : Number(pts[i][field])]);
      }
      return data;
    }
    function mkSeries(name, field, color) {
      var data = seriesData(field);
      // 与 renderDualTpsChart 同规则：稀疏点才显示 symbol
      var fvals = data.filter(function (d) { return d[1] != null; }).length;
      return {
        name: name, type: "line",
        symbol: "circle", symbolSize: 5,
        showSymbol: fvals <= 7,
        emphasis: { focus: "series" },
        lineStyle: { width: 2, color: color },
        itemStyle: { color: color },
        connectNulls: false,
        data: data,
      };
    }
    function mkScatter(name, field, color) {
      var iso = _isolatedPoints(seriesData(field));
      if (!iso.length) return null;
      return {
        name: name, type: "scatter",
        symbol: "circle", symbolSize: 7,
        itemStyle: { color: color },
        z: 5,
        data: iso,
      };
    }
    var tsIndex = {};
    pts.forEach(function (s) { tsIndex[s.timestamp] = s; });
    function dot(color) {
      return "<span style='display:inline-block;width:8px;height:8px;border-radius:50%;background:" +
        color + ";margin-right:6px'></span>";
    }
    function row(marker, name, val) {
      return "<div style='display:flex;justify-content:space-between;gap:16px'>" +
        "<span>" + marker + name + "</span><span style='font-variant-numeric:tabular-nums'>" +
        (val == null ? "--" : F.formatInt(val)) + "</span></div>";
    }
    function concTooltip(params) {
      if (!params || !params.length) return "";
      var ts0 = Math.round(((params[0] && params[0].value) ? params[0].value[0] : 0) / 1000);
      var src = tsIndex[ts0] || {};
      var lines = "<div style='font-weight:600;margin-bottom:4px'>" + F.formatHM(ts0) + "</div>";
      lines += row(dot(col.tpsPrompt), "处理中请求", src.requests_processing);
      lines += row(dot(col.power), "等待请求", src.requests_deferred);
      return lines;
    }
    c.setOption({
      animation: false,
      tooltip: Object.assign(baseTooltip(), { trigger: "axis", formatter: concTooltip }),
      legend: mobileLegend(p, ["处理中请求", "等待请求"]),
      grid: { left: 8, right: 8, top: 30, bottom: 4, containLabel: true },
      xAxis: _gpuTimeAxis(p, id, pts),
      yAxis: {
        type: "value", name: "请求数",
        nameTextStyle: { color: p.axis, fontSize: 10, align: "left" },
        min: 0,
        // 整数轴：~15% headroom 且至少留 2 的刻度空间（与 dualY 同规则）
        max: function (v) { return v && v.max ? Math.max(2, Math.ceil(v.max * 1.15)) : undefined; },
        minInterval: 1,
        axisLabel: baseAxisLabel(p, { formatter: function (v) { return F.formatInt(v); } }),
        splitLine: { lineStyle: { color: p.split } },
      },
      series: [
        mkSeries("处理中请求", "requests_processing", col.tpsPrompt),
        mkSeries("等待请求", "requests_deferred", col.power),
      ].concat([
        mkScatter("处理中请求", "requests_processing", col.tpsPrompt),
        mkScatter("等待请求", "requests_deferred", col.power),
      ].filter(Boolean)),
    }, true);
  }

  /* ================================================================
  1.3.2 图表：PCIe 吞吐趋势（Strata 主机；RX/TX MB/s，15s 采样落库）
  points: /api/strata/hardware-trend 的 {timestamp, pcie_rx_mb, pcie_tx_mb, ...}
  ================================================================ */
  function renderPcieTrendChart(id, points) {
    var c = chart(id);
    if (!c) return;
    var p = pal(), col = colors();
    var pts = (points || []).filter(function (s) {
      return s && s.timestamp != null &&
        (s.pcie_rx_mb != null || s.pcie_tx_mb != null);
    });
    if (pts.length === 0) {
      c.setOption({
        animation: false,
        title: {
          text: "暂无 PCIe 采样（15 秒/点，实时保留窗口内）",
          left: "center", top: "middle",
          textStyle: { color: p.empty, fontSize: 12, fontWeight: "normal" },
        },
        xAxis: { show: false, type: "value" },
        yAxis: { show: false, type: "value" },
        series: [],
      }, true);
      return;
    }
    c.setOption({
      animation: false,
      title: {},
      tooltip: Object.assign(baseTooltip(), {
        trigger: "axis",
        formatter: function (params) {
          if (!params || !params.length) return "";
          var ts0 = Math.round(params[0].value[0] / 1000);
          var head = "<div style='font-weight:600;margin-bottom:4px'>" + F.formatHM(ts0) + "</div>";
          var lines = head;
          params.forEach(function (it) {
            lines += "<div style='display:flex;justify-content:space-between;gap:16px'>" +
              "<span>" + it.marker + it.seriesName + "</span><span style='font-variant-numeric:tabular-nums'>" +
              (it.value[1] == null ? "--" : (it.value[1]).toFixed(2) + " MB/s") + "</span></div>";
          });
          return lines;
        },
      }),
      legend: mobileLegend(p, ["PCIe RX", "PCIe TX"]),
      grid: { left: 8, right: 8, top: 28, bottom: 4, containLabel: true },
      xAxis: _gpuTimeAxis(p, id, pts),
      yAxis: {
        type: "value",
        // 1.3.7 P3：千分位刻度（18,000 而非 18000）
        axisLabel: baseAxisLabel(p, { formatter: function (v) { return F.formatInt(v); } }),
        splitLine: { lineStyle: { color: p.split } },
      },
      series: [
        _pcieSeries("PCIe RX", "pcie_rx_mb", col.gpu[0], pts),
        _pcieSeries("PCIe TX", "pcie_tx_mb", col.gpu[1], pts),
      ],
    }, true);
  }

  function _pcieSeries(name, field, color, pts) {
    var data = [];
    for (var i = 0; i < pts.length; i++) {
      data.push([
        Math.round(pts[i].timestamp * 1000),
        pts[i][field] == null ? null : Number(pts[i][field]),
      ]);
    }
    return {
      name: name, type: "line",
      symbol: "circle", symbolSize: 4,
      showSymbol: pts.length <= 40,
      emphasis: { focus: "series" },
      lineStyle: { width: 2, color: color },
      itemStyle: { color: color },
      connectNulls: false,
      data: data,
    };
  }

  /* ================================================================
 图表 3：MTP Acceptance Rate 趋势（按天）
 rows: /api/daily 行（date, draft_tokens, accepted_tokens, mtp_accept_rate）
 ================================================================ */
  function renderMtpChart(containerId, id, rows) {
    var c = chart(id);
    if (!c) return;
    var p = pal(), col = colors();
    // rows: /api/mtp/range 的 days（{date, accept_rate}）。
    // 保留**全部日期位置**（7 天 -> 7 个位置；缺失日 accept_rate=null -> 断线/空位），
    // 形成完整 Calendar Timeline（§99-§100），不因为没数据就塌缩成 1 个点。
    var all = (rows || []).map(function (r) {
      return [r.date, r.accept_rate == null ? null : Number(r.accept_rate)];
    });
    var nonNull = all.filter(function (d) { return d[1] != null; });
    if (all.length === 0 || nonNull.length === 0) {
      setEmpty(containerId, true, "暂无 MTP 接受率数据",
        "所选范围内没有 MTP Draft 样本。产生 MTP 推理后显示 Draft Token 接受率趋势。");
      return;
    }
    setEmpty(containerId, false);
    c.setOption({
      animation: false,
      tooltip: Object.assign(baseTooltip(), {
        trigger: "axis",
        valueFormatter: function (v) { return v == null ? "--" : F.formatPercent(v); },
      }),
      legend: { show: false },
      grid: { left: 8, right: 8, top: 24, bottom: 4, containLabel: true },
      xAxis: {
        type: "category",
        data: all.map(function (d) { return d[0]; }),
        axisLabel: categoryDateAxisLabel(p, id, all.length),
        axisLine: { lineStyle: { color: p.split } },
        axisTick: { show: false },
      },
      yAxis: {
        type: "value", min: 0, max: 100,
        axisLabel: baseAxisLabel(p, { formatter: function (v) { return v + "%"; } }),
        splitLine: { lineStyle: { color: p.split } },
      },
      series: [{
        name: "Draft Token 接受率", type: "line",
        symbol: "circle", symbolSize: 5,
        showSymbol: nonNull.length <= 7,  // <=7 天显示点（§100-§102），30 天隐藏
        lineStyle: { width: 2, color: col.mtp },
        itemStyle: { color: col.mtp },
        connectNulls: false,               // 缺失日断线（不插 0 / 不连线）
        data: all.map(function (d) { return d[1]; }),
      }],
    }, true);
  }

  /* ================================================================
 图表 4：MTP Accepted Tokens by Draft Position
 只有 accepted 时标题必须叫 Accepted Tokens，不叫 Acceptance Rate）
 positions: /api/mtp positions（{position, accepted_tokens}）
 ================================================================ */
  function renderMtpPosChart(containerId, id, positions) {
    var c = chart(id);
    if (!c) return;
    var p = pal(), col = colors();
    var pos = positions || [];
    setEmpty(containerId, pos.length === 0, "无位置数据",
      // B14（1.5.0 阶段四）：文案随后端中性化——位置数据由报告方后端写入
      // （llama.cpp 与 Strata 均可能），且范围随 MTP 选择器（今日/7/30/全部）。
      "监控后端在所选范围（MTP 范围）内尚未报告按 Draft 位置的接受数据。");
    if (!pos.length) return;
    // 只有 4 根柱左右：bar 宽度 40~56px（§249），label 全显（§107-§108 interval=0）。
    // tooltip 只展示**已接受 count**（§104-§106：无 per-position 分母，禁止算接受率）。
    var posBw = 48;
    c.setOption({
      animation: false,
      tooltip: Object.assign(baseTooltip(), {
        trigger: "axis",
        axisPointer: { type: "shadow" },
        formatter: function (params) {
          var it = params[0];
          return "<div style='font-weight:600;margin-bottom:4px'>" + it.name + "</div>" +
            "已接受 Draft Token：<b>" + tokenTooltipValue(it.value) + "</b>";
        },
      }),
      grid: { left: 8, right: 8, top: 24, bottom: 4, containLabel: true },
      xAxis: {
        type: "category",
        data: pos.map(function (x) { return "位置 " + x.position; }),
        axisLabel: Object.assign(baseAxisLabel(p), { interval: 0 }),  // 位置 0~3 全显示
        axisLine: { lineStyle: { color: p.split } },
        axisTick: { show: false },
      },
      yAxis: {
        type: "value",
        axisLabel: baseAxisLabel(p, { formatter: function (v) { return F.formatTokenCount(v); } }),
        splitLine: { lineStyle: { color: p.split } },
      },
      series: [{
        name: "已接受 Draft Token", type: "bar", barMaxWidth: posBw,
        itemStyle: { color: col.mtp, borderRadius: [3, 3, 0, 0] },
        data: pos.map(function (x) { return x.accepted_tokens; }),
      }],
    }, true);
  }

  /* ================================================================
   1.5.0 B8 图表：多日能耗趋势（daily energy_wh 柱状图；GPU 页与系统页共用）
   points = [{date:'YYYY-MM-DD', wh:Number|null}]，按日期升序；wh=null 的
   日子跳过（无功耗遥测不积分，不按 0 计——与 renderGpuEnergy 同口径）。 */
  function renderEnergyTrendChart(containerId, id, points) {
    var c = chart(id);
    if (!c) return;
    var p = pal(), col = colors();
    var pts = (points || []).filter(function (x) { return x && x.wh != null; });
    setEmpty(containerId, pts.length === 0, "无能耗数据",
      "近 30 日没有可积分估算的功耗采样（或后端未报告功耗遥测）。");
    if (!pts.length) return;
    c.setOption({
      animation: false,
      tooltip: Object.assign(baseTooltip(), {
        trigger: "axis",
        axisPointer: { type: "shadow" },
        formatter: function (params) {
          var it = params[0];
          return "<div style='font-weight:600;margin-bottom:4px'>" + it.name + "</div>" +
            "能耗（估算）：<b>" + F.formatEnergy(it.value) + "</b>";
        },
      }),
      grid: { left: 8, right: 8, top: 24, bottom: 4, containLabel: true },
      xAxis: {
        type: "category",
        data: pts.map(function (x) { return x.date.slice(5); }),
        axisLabel: Object.assign(baseAxisLabel(p), { interval: "auto" }),
        axisLine: { lineStyle: { color: p.split } },
        axisTick: { show: false },
      },
      yAxis: {
        type: "value",
        axisLabel: baseAxisLabel(p),
        splitLine: { lineStyle: { color: p.split } },
      },
      series: [{
        name: "能耗（估算）", type: "bar", barMaxWidth: 28,
        itemStyle: { color: col.power, borderRadius: [3, 3, 0, 0] },
        data: pts.map(function (x) { return x.wh; }),
      }],
    }, true);
  }

  /* ================================================================
  1.5.0 B3 图表：延迟趋势（Strata；TTFT / ITL / E2E 的 P50 时序）
  series: /api/strata/latency?series=true ->
    {bucket_s, metrics:{ttft/itl/e2e:[{t,p50,p95,count},...]}}
  - Y 轴对数：TTFT/ITL 毫秒级、E2E 秒级，同图三个数量级；
  - count=0 桶 p50/p95=null -> 断线（connectNulls:false），绝不插 0；
  - P95 与样本数进 tooltip（不占 legend 位）；
  - 空态复用 chart-box overlay（setEmpty）。
  ================================================================ */
  /* 延迟格式化（秒入参；与 app.js _fmtLatencyMs 口径一致） */
  function _fmtLatencySec(sec) {
    if (sec == null) return "--";
    var ms = sec * 1000;
    if (ms < 1) return ms.toFixed(2) + " ms";
    if (ms < 1000) return ms.toFixed(0) + " ms";
    if (sec < 60) return sec.toFixed(2).replace(/\.?0+$/, "") + " s";
    return F.formatDuration(sec);
  }

  function renderLatencyTrendChart(containerId, id, series) {
    var c = chart(id);
    if (!c) return;
    var p = pal(), col = colors();
    var m = (series && series.metrics) || {};
    var defs = [
      { k: "ttft", name: "TTFT", color: col.tpsPrompt },
      { k: "itl", name: "ITL", color: col.mtp },
      { k: "e2e", name: "E2E", color: col.tpsDecode },
    ];
    // 空态：所有系列没有任何有样本的桶
    var any = false;
    defs.forEach(function (s) {
      (m[s.k] || []).forEach(function (pt) { if (pt && pt.count > 0) any = true; });
    });
    if (!any) {
      setEmpty(containerId, true, "暂无延迟趋势数据",
        "所选时间范围内没有请求延迟样本。");
      return;
    }
    setEmpty(containerId, false);
    // 时间轴：各系列时间戳并集（后端输出对齐桶；防御性合并乱序/缺失）
    var tsSet = {};
    defs.forEach(function (s) {
      (m[s.k] || []).forEach(function (pt) {
        if (pt && pt.t != null) tsSet[Math.round(pt.t * 1000)] = true;
      });
    });
    var tsMs = Object.keys(tsSet).map(Number).sort(function (a, b) { return a - b; });
    // ms 查表：metric -> Math.round(t*1000) -> point（与 data x 值精确一致，无浮点漂移）
    var idx = {};
    defs.forEach(function (s) {
      idx[s.k] = {};
      (m[s.k] || []).forEach(function (pt) {
        if (pt && pt.t != null) idx[s.k][Math.round(pt.t * 1000)] = pt;
      });
    });
    var built = [];
    defs.forEach(function (s) {
      var data = tsMs.map(function (ms) {
        var pt = idx[s.k][ms];
        // 对数轴画不了 <=0：count=0 / p50 缺失或非正一律 null（断线）
        var v = pt && pt.count > 0 && pt.p50 != null && pt.p50 > 0
          ? Number(pt.p50) : null;
        return [ms, v];
      });
      var nn = nonNullCount(data.map(function (d) { return d[1]; }));
      built.push({
        def: s,
        series: {
          name: s.name, type: "line",
          symbol: "circle", symbolSize: 5,
          showSymbol: nn <= 7,  // 单点/少点必须显示 symbol（BUG-E/§59）
          emphasis: { focus: "series" },
          lineStyle: { width: 2, color: s.color },
          itemStyle: { color: s.color },
          connectNulls: false,
          data: data,
        },
      });
    });
    var axisPts = tsMs.map(function (ms) { return { timestamp: ms / 1000 }; });
    c.setOption({
      animation: false,
      tooltip: Object.assign(baseTooltip(), {
        trigger: "axis",
        formatter: function (params) {
          if (!params || !params.length) return "";
          var ms0 = Math.round(params[0].value[0]);
          var markerBy = {};
          params.forEach(function (it) { markerBy[it.seriesName] = it.marker || ""; });
          var lines = "<div style='font-weight:600;margin-bottom:4px'>" +
            F.formatHM(ms0 / 1000) + "</div>";
          built.forEach(function (o) {
            var pt = idx[o.def.k][ms0];
            if (!pt || !(pt.count > 0)) return;
            lines += "<div style='display:flex;justify-content:space-between;gap:16px'>" +
              "<span>" + (markerBy[o.def.name] || "") + o.def.name + "</span>" +
              "<span style='font-variant-numeric:tabular-nums'>P50 " + _fmtLatencySec(pt.p50) +
              (pt.p95 != null ? " · P95 " + _fmtLatencySec(pt.p95) : "") +
              " · " + F.formatInt(pt.count) + " 样本</span></div>";
          });
          return lines;
        },
      }),
      legend: mobileLegend(p, defs.map(function (s) { return s.name; })),
      grid: { left: 8, right: 8, top: 32, bottom: 4, containLabel: true },
      xAxis: _gpuTimeAxis(p, id, axisPts),
      yAxis: {
        type: "log",
        // 轴刻度紧凑 ms/s（对数轴刻度为 10 的幂，formatter 覆盖 0.1ms~1000s）
        axisLabel: baseAxisLabel(p, {
          formatter: function (v) {
            if (v >= 1) return (v >= 10 ? v.toFixed(0) : v.toFixed(1)) + "s";
            var ms = v * 1000;
            return (ms >= 10 ? Math.round(ms) : ms.toFixed(1)) + "ms";
          },
        }),
        splitLine: { lineStyle: { color: p.split } },
      },
      series: built.map(function (o) { return o.series; }),
    }, true);
  }

  /* ================================================================
 GPU 图表（不同量级不共用 Y 轴）
 - Utilization + VRAM：0-100%（同一张图，VRAM 虚线区分）
 - Power：W（独立图）
 - Temperature：°C（独立图）
 data: /api/gpu/live {gpus:[{uuid,index,name,points:[...]}]}
 visible: {uuid: bool} 显隐控制
 ================================================================ */
  function _gpuTimeAxis(p, containerId, data) {
    // data: GPU 数组（[{points:[...]}]）或平铺 points 数组（TPS/系统）。
    var span = 0;
    (data || []).forEach(function (g) {
      if (g && g.points) span = Math.max(span, _pointsSpan(g.points));
      else if (g && g.timestamp != null) span = Math.max(span, _pointsSpan([g]));
    });
    return {
      type: "time",
      axisLabel: timeAxisLabel(p, containerId, {
        formatter: function (v) { return F.formatHM(v / 1000); },
        spanMs: span,
      }),
      axisLine: { lineStyle: { color: p.split } },
      axisTick: { show: false },
      splitLine: { show: false },
    };
  }

  function _gpuLegend(p) {
    return { textStyle: { color: p.axis, fontSize: 10 }, top: 0, type: "scroll" };
  }

  function _gpuSeries(gpu, field, col, opts) {
    var idx = gpu.index == null ? "?" : gpu.index;
    var color = (opts && opts.color) || col.gpu[Number(idx) % col.gpu.length];
    var vals = (gpu.points || []).map(function (pt) {
      return pt[field] == null ? null : Number(pt[field]);
    });
    // GPU-001：该 GPU 不支持此传感器（全 null）时
    // 不建 series——否则 ECharts 会在 legend 留一条永远没有数据的项。
    if (nonNullCount(vals) === 0) return null;
    var s = {
      name: "GPU " + idx + (opts && opts.suffix ? " " + opts.suffix : ""),
      type: "line", symbol: "circle", symbolSize: 4,
      lineStyle: { width: 2, color: color },
      itemStyle: { color: color },
      connectNulls: false,
      data: (gpu.points || []).map(function (pt, i) {
        return [Math.round(pt.timestamp * 1000), vals[i]];
      }),
    };
    if (opts && opts.dashed) s.lineStyle.type = "dashed";
    // BUG-E：单点数据必须显示点
    return Object.assign(s, singlePointOpts(nonNullCount(vals)));
  }

  function _hasGpuPoints(data) {
    return (data && data.gpus || []).some(function (g) { return (g.points || []).length > 0; });
  }

  /* BUG-D（字段级空态——某传感器全部为 null（不支持）
 与"有数据"区分，避免把 N/A 画成 0 或留一张看似有数据的空图。 */
  function _hasGpuField(data, field) {
    return (data && data.gpus || []).some(function (g) {
      return (g.points || []).some(function (pt) { return pt[field] != null; });
    });
  }

  /* Round-4 GPU 页：per-GPU 分组 tooltip（同一时刻各 GPU 的利用率 / 显存占用率 /
     显存 used/total 绝对值；按 GPU 名分组，不再 4 条 legend 平铺）。
     series name 形如 "GPU 0" / "GPU 0 显存占用"；gpuMap 由调用方提供 idx->meta，
     meta.pointsByMs 为预建的 ms->point 索引（O(1) 查绝对值，避免每帧扫全量点）。 */
  function _gpuGroupedTooltip(gpuMap, fmtVal) {
    return function (params) {
      if (!params || !params.length) return "";
      var ts = params[0].axisValue;
      var t = ts ? new Date(ts) : null;
      var head = t ? F.formatHM(t.getTime() / 1000) : (ts || "");
      var out = [head];
      var byGpu = {};
      var order = [];
      params.forEach(function (sp) {
        var m = (/^GPU (\d+)[ ]*/).exec(sp.seriesName || "");
        var gidx = m ? m[1] : "?";
        if (!byGpu[gidx]) { byGpu[gidx] = []; order.push(gidx); }
        byGpu[gidx].push(sp);
      });
      order.forEach(function (gidx) {
        var meta = gpuMap[gidx] || {};
        out.push("&#10009; " + (meta.name || ("GPU " + gidx)));
        byGpu[gidx].forEach(function (sp) {
          var isMem = sp.seriesName.indexOf("显存占用") > 0;
          var label = isMem ? "显存占用率" : "利用率";
          var val = sp.value == null ? "--" : fmtVal(sp.value);
          var line = "　" + label + "　" + val;
          if (isMem && meta.pointsByMs) {
            var pt = meta.pointsByMs[ts];
            if (pt && pt.memory_used_mb != null && pt.memory_total_mb != null) {
              line += "（" + F.formatVramMb(pt.memory_used_mb, pt.memory_total_mb) + "）";
            }
          }
          out.push(line);
        });
      });
      return out.join("<br>");
    };
  }

  function renderGpuUtilChart(containerId, id, data, visible) {
    var c = chart(id);
    if (!c) return;
    var p = pal(), col = colors();
    var gpus = (data && data.gpus || []).filter(function (g) { return !visible || visible[g.uuid] !== false; });
    var subset = { gpus: gpus };
    setEmpty(containerId, !_hasGpuField(subset, "utilization_percent"), "无 GPU 样本",
      "GPU 监控采集到样本后显示 GPU 利用率与显存占用历史。");
    if (!gpus.length) return;
    var series = [];
    var gpuMap = {};
    gpus.forEach(function (g) {
      var idx = g.index == null ? "?" : g.index;
      var pts = g.points || [];
      var byMs = {};
      pts.forEach(function (pt) { byMs[Math.round(pt.timestamp * 1000)] = pt; });
      gpuMap[idx] = { name: "GPU " + idx + (g.name ? " · " + g.name : ""), pointsByMs: byMs };
      var u = _gpuSeries(g, "utilization_percent", col, {});
      var m = _gpuSeries(g, "memory_usage_percent", col, { suffix: "显存占用", dashed: true });
      if (u) series.push(u);
      if (m) series.push(m);
    });
    if (!series.length) { setEmpty(containerId, true, "无 GPU 样本", "GPU 监控采集到样本后显示 GPU 利用率与显存占用历史。"); return; }
    c.setOption({
      animation: false,
      tooltip: Object.assign(baseTooltip(), {
        trigger: "axis",
        formatter: _gpuGroupedTooltip(gpuMap, function (v) { return F.formatPercent(v, 0); }),
      }),
      legend: { show: false },
      grid: { left: 8, right: 8, top: 16, bottom: 4, containLabel: true },
      xAxis: _gpuTimeAxis(p, id, gpus),
      yAxis: {
        type: "value", min: 0, max: 100,
        axisLabel: baseAxisLabel(p, { formatter: function (v) { return v + "%"; } }),
        splitLine: { lineStyle: { color: p.split } },
      },
      series: series,
    }, true);
  }

  function renderGpuPowerChart(containerId, id, data, visible) {
    var c = chart(id);
    if (!c) return;
    var p = pal(), col = colors();
    var gpus = (data && data.gpus || []).filter(function (g) { return !visible || visible[g.uuid] !== false; });
    var subset = { gpus: gpus };
    setEmpty(containerId, !_hasGpuField(subset, "power_draw_w"), "无功耗数据",
      "GPU 未报告功耗传感器（不支持）或尚未采集到功耗样本。");
    if (!gpus.length) return;
    var series = [];
    var limitByGpu = {};   // Round-4：tooltip 附带"功耗上限 / 占上限"（取该 GPU 最近一个非空 limit）
    gpus.forEach(function (g) {
      var limit = null;
      var pts = g.points || [];
      for (var i = pts.length - 1; i >= 0; i--) { if (pts[i].power_limit_w != null) { limit = pts[i].power_limit_w; break; } }
      limitByGpu[g.index == null ? "?" : g.index] = limit;
      var s = _gpuSeries(g, "power_draw_w", col, {});
      if (s) series.push(s);
    });
    if (!series.length) { setEmpty(containerId, true, "无功耗数据", "GPU 未报告功耗传感器（不支持）或尚未采集到功耗样本。"); return; }
    c.setOption({
      animation: false,
      tooltip: Object.assign(baseTooltip(), {
        trigger: "axis",
        formatter: function (params) {
          if (!params || !params.length) return "";
          var ts = params[0].axisValue;
          var t = ts ? new Date(ts) : null;
          var out = [t ? F.formatHM(t.getTime() / 1000) : (ts || "")];
          params.forEach(function (sp) {
            var m = (/^GPU (\d+)[ ]*/).exec(sp.seriesName || "");
            var gidx = m ? m[1] : "?";
            var val = sp.value == null ? "--" : F.formatPower(sp.value);
            var line = "　" + (sp.seriesName) + "　" + val;
            var limit = limitByGpu[gidx];
            if (limit != null) {
              var pct = sp.value == null ? null : (sp.value / limit * 100);
              line += "（上限 " + F.formatPower(limit) + (pct != null ? " · 占 " + F.formatPercent(pct, 0) : "") + "）";
            }
            out.push(line);
          });
          return out.join("<br>");
        },
      }),
      legend: _gpuLegend(p),
      grid: { left: 8, right: 8, top: 32, bottom: 4, containLabel: true },
      xAxis: _gpuTimeAxis(p, id, gpus),
      yAxis: {
        type: "value",
        axisLabel: baseAxisLabel(p, { formatter: function (v) { return v >= 1000 ? (v / 1000) + "kW" : v + "W"; } }),
        splitLine: { lineStyle: { color: p.split } },
      },
      series: series,
    }, true);
  }

  function renderGpuTempChart(containerId, id, data, visible) {
    var c = chart(id);
    if (!c) return;
    var p = pal(), col = colors();
    var gpus = (data && data.gpus || []).filter(function (g) { return !visible || visible[g.uuid] !== false; });
    var subset = { gpus: gpus };
    setEmpty(containerId, !_hasGpuField(subset, "temperature_c"), "无温度数据",
      "GPU 未报告温度传感器（不支持）或尚未采集到温度样本。");
    if (!gpus.length) return;
    var series = [];
    gpus.forEach(function (g) { var s = _gpuSeries(g, "temperature_c", col, {}); if (s) series.push(s); });
    if (!series.length) { setEmpty(containerId, true, "无温度数据", "GPU 未报告温度传感器（不支持）或尚未采集到温度样本。"); return; }
    // 1.1.3：温度轴 nice lower bound ≈ min(data)-10（clamp ≥0），
    // 避免 50-70°C 被 0 基线压扁看不出波动。
    var tmin = Infinity;
    gpus.forEach(function (g) { (g.points || []).forEach(function (pt) {
      if (pt.temperature_c != null) tmin = Math.min(tmin, Number(pt.temperature_c));
    }); });
    var tFloor = !isFinite(tmin) ? 0 : Math.max(0, Math.floor((tmin - 10) / 10) * 10);
    c.setOption({
      animation: false,
      tooltip: Object.assign(baseTooltip(), {
        trigger: "axis",
        valueFormatter: function (v) { return v == null ? "--" : F.formatTemp(v); },
      }),
      legend: _gpuLegend(p),
      grid: { left: 8, right: 8, top: 32, bottom: 4, containLabel: true },
      xAxis: _gpuTimeAxis(p, id, gpus),
      yAxis: {
        type: "value", min: tFloor,
        axisLabel: baseAxisLabel(p, { formatter: function (v) { return v + "\u00B0C"; } }),
        splitLine: { lineStyle: { color: p.split } },
      },
      series: series,
    }, true);
  }

  /* Round-4 GPU 页「更多趋势」（折叠区）：风扇转速 + SM/显存时钟历史。
     数据已在 gpu_samples 持久化（fan_percent / sm_clock_mhz / memory_clock_mhz），
     无需迁移。字段全 null 的 GPU 不建 series（GPU-001 同规则）。 */
  function renderGpuFanChart(containerId, id, data, visible) {
    var c = chart(id);
    if (!c) return;
    var p = pal(), col = colors();
    var gpus = (data && data.gpus || []).filter(function (g) { return !visible || visible[g.uuid] !== false; });
    var subset = { gpus: gpus };
    setEmpty(containerId, !_hasGpuField(subset, "fan_percent"), "无风扇数据",
      "GPU 未报告风扇转速（不支持，如被动散热卡）或尚未采集到风扇样本。");
    if (!gpus.length) return;
    var series = [];
    gpus.forEach(function (g) { var s = _gpuSeries(g, "fan_percent", col, {}); if (s) series.push(s); });
    if (!series.length) { setEmpty(containerId, true, "无风扇数据", "GPU 未报告风扇转速（不支持，如被动散热卡）或尚未采集到风扇样本。"); return; }
    c.setOption({
      animation: false,
      tooltip: Object.assign(baseTooltip(), {
        trigger: "axis",
        valueFormatter: function (v) { return v == null ? "--" : F.formatPercent(v, 0); },
      }),
      legend: _gpuLegend(p),
      grid: { left: 8, right: 8, top: 32, bottom: 4, containLabel: true },
      xAxis: _gpuTimeAxis(p, id, gpus),
      yAxis: {
        type: "value", min: 0, max: 100,
        axisLabel: baseAxisLabel(p, { formatter: function (v) { return v + "%"; } }),
        splitLine: { lineStyle: { color: p.split } },
      },
      series: series,
    }, true);
  }

  function renderGpuClockChart(containerId, id, data, visible) {
    var c = chart(id);
    if (!c) return;
    var p = pal(), col = colors();
    var gpus = (data && data.gpus || []).filter(function (g) { return !visible || visible[g.uuid] !== false; });
    var subset = { gpus: gpus };
    var hasSm = _hasGpuField(subset, "sm_clock_mhz");
    var hasMem = _hasGpuField(subset, "memory_clock_mhz");
    setEmpty(containerId, !hasSm && !hasMem, "无时钟数据",
      "GPU 未报告时钟或尚未采集到时钟样本。");
    if (!gpus.length) return;
    var series = [];
    gpus.forEach(function (g) {
      var sm = _gpuSeries(g, "sm_clock_mhz", col, { suffix: "SM" });
      var mem = _gpuSeries(g, "memory_clock_mhz", col, { suffix: "显存", dashed: true });
      if (sm) series.push(sm);
      if (mem) series.push(mem);
    });
    if (!series.length) { setEmpty(containerId, true, "无时钟数据", "GPU 未报告时钟或尚未采集到时钟样本。"); return; }
    c.setOption({
      animation: false,
      tooltip: Object.assign(baseTooltip(), {
        trigger: "axis",
        valueFormatter: function (v) { return v == null ? "--" : Math.round(v) + " MHz"; },
      }),
      legend: _gpuLegend(p),
      grid: { left: 8, right: 8, top: 32, bottom: 4, containLabel: true },
      xAxis: _gpuTimeAxis(p, id, gpus),
      yAxis: {
        type: "value",
        axisLabel: baseAxisLabel(p, { formatter: function (v) { return v >= 1000 ? (v / 1000) + "GHz" : v + "MHz"; } }),
        splitLine: { lineStyle: { color: p.split } },
      },
      series: series,
    }, true);
  }

  /* ================================================================
 系统页图表（1.1）：CPU 利用率 / 磁盘 I/O / 网络
 时间轴与 GPU 图一致（time 轴 + HH:MM），空态/单点行为复用同一套。
 points: /api/system/live {points:[{timestamp, ...}]}
 ================================================================ */
  /* §242-§244：时间精度按 range——短窗口（<30m，含 15m）HH:mm:ss；长窗口 HH:mm。
     用数据实际跨度判定（降采样后仍可靠），窄屏交 timeAxisLabel 抽稀。 */
  function _sysTimeFmt(points) {
    var short = false;
    if (points && points.length > 1) {
      var spanMs = points[points.length - 1].timestamp - points[0].timestamp;
      if (spanMs <= 30 * 60 * 1000) short = true;
    }
    return short ? function (v) { return F.formatTime(v / 1000); }
                 : function (v) { return F.formatHM(v / 1000); };
  }
  function _sysTimeAxis(p, containerId, points) {
    return {
      type: "time",
      axisLabel: timeAxisLabel(p, containerId, { formatter: _sysTimeFmt(points), spanMs: _pointsSpan(points) }),
      axisLine: { lineStyle: { color: p.split } },
      axisTick: { show: false },
      splitLine: { show: false },
    };
  }
  /* §44-§45：系统历史折线——细线（1.5px）+ 极轻 area fill（0.06），
     不要大面积高透明填充（避免 0~100 跳变变成"实心蓝墙"）。 */
  function _sysLineSeries(points, field, color, name) {
    var vals = points.map(function (s) {
      return s[field] == null ? null : Number(s[field]);
    });
    if (nonNullCount(vals) === 0) return null;
    var data = points.map(function (s, i) {
      return [Math.round(s.timestamp * 1000), vals[i]];
    });
    return Object.assign({
      name: name, type: "line",
      lineStyle: { width: 1.5, color: color },
      itemStyle: { color: color },
      areaStyle: { color: color, opacity: 0.06 },
      connectNulls: false,
      data: data,
    }, singlePointOpts(nonNullCount(vals)));
  }

  function _sysHasField(points, field) {
    return (points || []).some(function (s) { return s[field] != null; });
  }
  /* §46/§239：chart header 分析摘要（当前 / 平均 / 峰值）。summary 来自 /api/system/live
     （原始样本上算，准确）。无数据 -> ""（不显示）。 */
  function _sysSummaryText(summary, key, fmt) {
    var st = summary && summary[key];
    if (!st || (st.current == null && st.avg == null && st.max == null)) return "";
    return "当前 " + (st.current != null ? fmt(st.current) : "--") +
      " · 平均 " + (st.avg != null ? fmt(st.avg) : "--") +
      " · 峰值 " + (st.max != null ? fmt(st.max) : "--");
  }
  function _setSysSummary(id, text) {
    var el = document.getElementById(id);
    if (el) { el.textContent = text || ""; el.style.display = text ? "" : "none"; }
  }
  function _sysAxisPointer() {
    // §245：AxisPointer 1px 细线，非大面积灰块
    return { type: "line", lineStyle: { width: 1, color: "rgba(128,128,128,0.5)" } };
  }

  /* CPU 利用率（0-100%，单系列；§43-§48 细线+轻填充 + 当前/平均/峰值） */
  function renderSysCpuChart(containerId, id, points, summary) {
    var c = chart(id);
    if (!c) return;
    var p = pal(), col = colors();
    points = points || [];
    _setSysSummary("sysCpuChartSummary", _sysSummaryText(summary, "cpu", function (v) { return F.formatPercent(v, 0); }));
    _setSysSummary("sysCpuSummary", _sysSummaryText(summary, "cpu", function (v) { return F.formatPercent(v, 0); }));
    setEmpty(containerId, !_sysHasField(points, "cpu_usage_percent"), "暂无 CPU 历史数据",
      "系统监控采集到 CPU 利用率样本后显示最近时段的曲线。");
    if (!points.length) return;
    var s = _sysLineSeries(points, "cpu_usage_percent", col.gpu[0], "CPU 利用率");
    c.setOption({
      animation: false,
      tooltip: Object.assign(baseTooltip(), {
        trigger: "axis",
        axisPointer: _sysAxisPointer(),
        valueFormatter: function (v) { return v == null ? "--" : F.formatPercent(v, 0); },
      }),
      legend: { show: false },
      grid: { left: 8, right: 8, top: 24, bottom: 4, containLabel: true },
      xAxis: _sysTimeAxis(p, id, points),
      yAxis: {
        type: "value", min: 0, max: 100,
        axisLabel: baseAxisLabel(p, { formatter: function (v) { return v + "%"; } }),
        splitLine: { lineStyle: { color: p.split } },
      },
      series: s ? [s] : [],
    }, true);
  }

  /* 内存使用趋势（%；tooltip 给 Used / Total，§66-§72 主图只用 % 不双 Y 轴） */
  function renderSysMemChart(containerId, id, points, summary) {
    var c = chart(id);
    if (!c) return;
    var p = pal(), col = colors();
    points = points || [];
    _setSysSummary("sysMemChartSummary", _sysSummaryText(summary, "memory", function (v) { return F.formatPercent(v, 0); }));
    _setSysSummary("sysMemSummary", _sysSummaryText(summary, "memory", function (v) { return F.formatPercent(v, 0); }));
    setEmpty(containerId, !_sysHasField(points, "memory_usage_percent"), "暂无内存历史数据",
      "系统监控采集到内存使用样本后显示趋势。");
    if (!points.length) return;
    var s = _sysLineSeries(points, "memory_usage_percent", col.gpu[3], "内存使用率");
    c.setOption({
      animation: false,
      tooltip: Object.assign(baseTooltip(), {
        trigger: "axis",
        axisPointer: _sysAxisPointer(),
        formatter: function (params) {
          var line = "";
          (params || []).forEach(function (it) {
            var row = _sysRowAt(points, it.value && it.value[0]);
            var used = row && row.memory_used_bytes != null ? F.formatMemory(row.memory_used_bytes) : "--";
            var total = row && row.memory_total_bytes != null ? F.formatMemory(row.memory_total_bytes) : "--";
            line += "<div style='font-weight:600;margin-bottom:4px'>" + F.formatDateTime(it.value ? it.value[0] : 0) + "</div>" +
              "<div>" + (it.marker || "") + "使用率 " + (it.value != null && it.value[1] != null ? F.formatPercent(it.value[1], 0) : "--") + "</div>" +
              "<div>" + used + " / " + total + "（已用 / 总量）</div>";
          });
          return line;
        },
      }),
      legend: { show: false },
      grid: { left: 8, right: 8, top: 24, bottom: 4, containLabel: true },
      xAxis: _sysTimeAxis(p, id, points),
      yAxis: {
        type: "value", min: 0, max: 100,
        axisLabel: baseAxisLabel(p, { formatter: function (v) { return v + "%"; } }),
        splitLine: { lineStyle: { color: p.split } },
      },
      series: s ? [s] : [],
    }, true);
  }
  function _sysRowAt(points, ts) {
    if (!ts || !points.length) return points[points.length - 1];
    var t = ts;
    for (var i = points.length - 1; i >= 0; i--) {
      if (Math.abs(points[i].timestamp - t) < 1) return points[i];
    }
    return points[points.length - 1];
  }

  /* 磁盘 I/O（读/写 B/s，tooltip 自动 KB/s~GB/s） */
  function renderSysDiskChart(containerId, id, points) {
    var c = chart(id);
    if (!c) return;
    var p = pal(), col = colors();
    points = points || [];
    setEmpty(containerId, !_sysHasField(points, "disk_read_bps") && !_sysHasField(points, "disk_write_bps"), "暂无磁盘 I/O 数据",
      "系统监控采集到磁盘读写速率后显示。");
    if (!points.length) return;
    var series = [];
    var r = _sysLineSeries(points, "disk_read_bps", col.gpu[0], "读");
    var w = _sysLineSeries(points, "disk_write_bps", col.gpu[2], "写");
    if (r) series.push(r);
    if (w) series.push(w);
    if (!series.length) { setEmpty(containerId, true, "暂无磁盘 I/O 数据", "系统监控采集到磁盘读写速率后显示。"); return; }
    c.setOption({
      animation: false,
      tooltip: Object.assign(baseTooltip(), {
        trigger: "axis",
        axisPointer: _sysAxisPointer(),
        valueFormatter: function (v) { return v == null ? "--" : F.formatBytes(v) + "/s"; },
      }),
      legend: {
        data: ["读", "写"],
        textStyle: { color: p.axis, fontSize: 12 }, top: 0, right: 0,
        icon: "rect", itemWidth: 10, itemHeight: 10, itemGap: 14,
      },
      grid: { left: 8, right: 8, top: 32, bottom: 4, containLabel: true },
      xAxis: _sysTimeAxis(p, id, points),
      yAxis: {
        type: "value",
        axisLabel: baseAxisLabel(p, { formatter: function (v) { return F.formatBytes(v); } }),
        splitLine: { lineStyle: { color: p.split } },
      },
      series: series,
    }, true);
  }

  /* 网络（接收/发送 B/s） */
  function renderSysNetChart(containerId, id, points) {
    var c = chart(id);
    if (!c) return;
    var p = pal(), col = colors();
    points = points || [];
    setEmpty(containerId, !_sysHasField(points, "network_rx_bps") && !_sysHasField(points, "network_tx_bps"), "暂无网络数据",
      "系统监控采集到网络收发速率后显示。");
    if (!points.length) return;
    var series = [];
    var rx = _sysLineSeries(points, "network_rx_bps", col.gpu[0], "接收");
    var tx = _sysLineSeries(points, "network_tx_bps", col.gpu[1], "发送");
    if (rx) series.push(rx);
    if (tx) series.push(tx);
    if (!series.length) { setEmpty(containerId, true, "暂无网络数据", "系统监控采集到网络收发速率后显示。"); return; }
    c.setOption({
      animation: false,
      tooltip: Object.assign(baseTooltip(), {
        trigger: "axis",
        axisPointer: _sysAxisPointer(),
        valueFormatter: function (v) { return v == null ? "--" : F.formatBytes(v) + "/s"; },
      }),
      legend: {
        data: ["接收", "发送"],
        textStyle: { color: p.axis, fontSize: 12 }, top: 0, right: 0,
        icon: "rect", itemWidth: 10, itemHeight: 10, itemGap: 14,
      },
      grid: { left: 8, right: 8, top: 32, bottom: 4, containLabel: true },
      xAxis: _sysTimeAxis(p, id, points),
      yAxis: {
        type: "value",
        axisLabel: baseAxisLabel(p, { formatter: function (v) { return F.formatBytes(v); } }),
        splitLine: { lineStyle: { color: p.split } },
      },
      series: series,
    }, true);
  }

  /* 监测组件功耗趋势（W；§129-§132 单系列 总监测功耗，无历史时隐藏） */
  function renderSysPowerChart(containerId, id, points, summary) {
    var c = chart(id);
    if (!c) return;
    var p = pal(), col = colors();
    points = points || [];
    setEmpty(containerId, !_sysHasField(points, "monitored_component_power_w"), "暂无功耗历史数据",
      "有可读取的组件功耗传感器（CPU Package / GPU）且采集到历史后显示趋势。");
    if (!points.length) return;
    var s = _sysLineSeries(points, "monitored_component_power_w", col.gpu[2], "监测组件功耗");
    if (!s) { setEmpty(containerId, true, "暂无功耗历史数据", "有可读取的组件功耗传感器且采集到历史后显示趋势。"); return; }
    c.setOption({
      animation: false,
      tooltip: Object.assign(baseTooltip(), {
        trigger: "axis",
        axisPointer: _sysAxisPointer(),
        valueFormatter: function (v) { return v == null ? "--" : F.formatPower(v); },
      }),
      legend: { show: false },
      grid: { left: 8, right: 8, top: 24, bottom: 4, containLabel: true },
      xAxis: _sysTimeAxis(p, id, points),
      yAxis: {
        type: "value",
        axisLabel: baseAxisLabel(p, { formatter: function (v) { return F.formatPower(v); } }),
        splitLine: { lineStyle: { color: p.split } },
      },
      series: [s],
    }, true);
  }

  /* Round-5 History 页：完整性趋势（采集覆盖率 0-100% 主折线 + X 轴附近缺口小标记，
     不双 Y 轴，§70-71）。points: [{ts,label,coverage,valid_seconds,eligible_seconds,
     gap_count,possible_token_loss,is_today}]。coverage=null 的桶画断线（监测前/无窗口，
     §74/76）。点击由 app.js 绑 events（charts.chart('chartHistoryTrend').on('click')）。 */
  function renderIntegrityTrend(containerId, id, points) {
    var c = chart(id);
    if (!c) return;
    var p = pal(), col = colors();
    points = points || [];
    var anyCov = points.some(function (pt) { return pt.coverage != null; });
    setEmpty(containerId, !anyCov, "暂无监测完整性历史数据", "监测运行并产生采样后，这里显示采集覆盖率趋势。");
    if (!anyCov) return;
    var covCol = col.output, gapCol = col.power;
    var labels = points.map(function (pt) { return pt.label; });
    var covData = points.map(function (pt) { return pt.coverage == null ? null : Number(pt.coverage); });
    // 缺口小标记：有缺口的桶在 X 轴附近（y≈0）画 amber 小点（symbolSize 固定小，不双 Y 轴）
    var gapData = points.map(function (pt) { return (pt.gap_count && pt.gap_count > 0) ? 0.5 : null; });
    c.setOption({
      animation: false,
      tooltip: Object.assign(baseTooltip(), {
        trigger: "axis",
        axisPointer: { type: "line", lineStyle: { color: p.split } },
        formatter: function (params) {
          var it = (params || [])[0];
          if (!it || it.dataIndex == null) return "";
          var pt = points[it.dataIndex];
          if (!pt) return "";
          var head = (pt.is_today ? "今天 · " : "") + pt.label;
          if (pt.coverage == null) {
            return "<div style='font-weight:600;margin-bottom:4px'>" + head + "</div><div>未开始监测 / 无有效采集数据</div>";
          }
          var lines = "<div style='font-weight:600;margin-bottom:4px'>" + head + "</div>" +
            "<div>" + (it.marker || "") + "采集覆盖率 " + F.formatPercent(pt.coverage, 1) + "</div>" +
            "<div>有效采样 " + (pt.valid_seconds != null ? Math.round(pt.valid_seconds).toLocaleString("zh-CN") + " 秒" : "--") + "</div>" +
            "<div>预期采样 " + (pt.eligible_seconds != null ? Math.round(pt.eligible_seconds).toLocaleString("zh-CN") + " 秒" : "--") + "</div>" +
            "<div>采集缺口 " + (pt.gap_count || 0) + "</div>" +
            "<div>可能 Token 丢失 " + (pt.possible_token_loss ? "是" : "0") + "</div>";
          return lines;
        },
      }),
      legend: { show: false },
      grid: { left: 8, right: 8, top: 20, bottom: 4, containLabel: true },
      xAxis: {
        type: "category", data: labels,
        axisLabel: { color: p.axisWeak, fontSize: 11, hideOverlap: true, interval: "auto" },
        axisLine: { lineStyle: { color: p.split } },
        axisTick: { show: false },
      },
      yAxis: {
        type: "value", min: 0, max: 100,
        axisLabel: baseAxisLabel(p, { formatter: function (v) { return v + "%"; } }),
        splitLine: { lineStyle: { color: p.split } },
      },
      series: [
        {
          name: "采集覆盖率", type: "line",
          lineStyle: { width: 1.5, color: covCol },
          itemStyle: { color: covCol },
          areaStyle: { color: covCol, opacity: 0.06 },
          connectNulls: false,
          data: covData,
        },
        {
          name: "采集缺口", type: "scatter",
          symbolSize: 5, itemStyle: { color: gapCol },
          data: gapData, zlevel: 2, silent: true,
        },
      ],
    }, true);
  }

  window.LM = window.LM || {};
  LM.charts = {
    setTheme: function (t) { currentTheme = t === "light" ? "light" : "dark"; },
    theme: function () { return currentTheme; },
    chart: chart,
    ensurePageCharts: ensurePageCharts,
    retheme: retheme,
    instanceCount: instanceCount,
    renderUsageChart: renderUsageChart,
    renderIntegrityTrend: renderIntegrityTrend,
    renderUsageHourlyChart: renderUsageHourlyChart,
    setEmpty: setEmpty,
    renderTpsChart: renderTpsChart,
    renderDualTpsChart: renderDualTpsChart,
    // 1.7 Iris：并发趋势（性能页高级区；处理中/等待请求）
    renderConcurrencyChart: renderConcurrencyChart,
    renderMtpChart: renderMtpChart,
    renderMtpPosChart: renderMtpPosChart,
    renderEnergyTrendChart: renderEnergyTrendChart,
    renderGpuUtilChart: renderGpuUtilChart,
    renderGpuPowerChart: renderGpuPowerChart,
    renderGpuTempChart: renderGpuTempChart,
    renderGpuFanChart: renderGpuFanChart,
    renderGpuClockChart: renderGpuClockChart,
    renderSysCpuChart: renderSysCpuChart,
    renderSysMemChart: renderSysMemChart,
    renderSysDiskChart: renderSysDiskChart,
    renderSysNetChart: renderSysNetChart,
    renderSysPowerChart: renderSysPowerChart,
    renderPcieTrendChart: renderPcieTrendChart,
    renderLatencyTrendChart: renderLatencyTrendChart,
    // 1.6.0 问题2：缺口断点纯函数（check_frontend 功能测试依赖）
    _gapBreaks: _gapBreaks,
    // 1.6.0 问题3：请求代次守卫工厂（check_frontend 逆序返回测试依赖）
    createReqGuard: createReqGuard,
  };
})();
