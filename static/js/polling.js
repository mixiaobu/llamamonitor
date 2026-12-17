/* ============================================================
  TokenMonitor — Polling v2（1.5.0 阶段三）
  中央轮询调度器：
  - 所有周期任务统一注册（命名任务 + 间隔 + 可见性策略 + 页面作用域）；
  - 动态 API（spec §四 阶段三）：register / update / restart / refresh /
    refreshAllNow / pause / resume / remove / audit / setPage；
  - in-flight 守卫（上一轮未返回则跳过本轮，不重叠）；in-flight 期间的
    立即刷新请求排队（pendingImmediate），轮次结束后补跑一次（C2 修复：
    原实现直接丢弃）；
  - 页面作用域（C3 修复）：任务可声明 pages 白名单；LM.nav 切页调用
    LM.poll.setPage(page) 后，不属于当前页的任务停止计时器（不再全局
    常跑），回到该页自动恢复；
  - 最小间隔 1000ms（AUDIT-WEB-007 保留：config 写 0 不变忙循环）；
  - 可见性策略：
    visibleOnly=false（默认）：窗口隐藏仍按间隔跑（30s/120s 类，
    与语义一致：隐藏时有效频率约 30s）；
    visibleOnly=true：隐藏时跳过本轮（1.2 起数据任务统一 2s 节奏）；
  - 应用可见性 = document.visibilityState AND window.__appVisible
    （pywebview 窗口 hide 时 Python 侧 evaluate_js 置 false，UI-024）；
  - 回到前台：立即全量刷新一次；
  - 任务异常不导致调度器停止（每任务 lastError/consecutiveFailures
    进 audit；run 可收到自增 seq——旧响应防覆盖，spec §四.4）；
  - 任务注册后永不重复创建（UI-023/no duplicate timers）。
  1.5.0 向后兼容：1.2.x 的 12 个导出全部保留，audit() 返回结构为
  超集（旧字段 intervalMs/visibleOnly/inFlight/started 不变）。
  ============================================================ */
(function () {
  "use strict";

  var tasks = new Map();
  var appVisible = true;   // Python 桥（窗口真实可见性）
  var currentPage = null;  // 1.5.0：当前页面名（LM.nav 切页时 setPage）
  var seqCounter = {};     // 1.5.0：旧响应防覆盖序列（按 key，spec §四.4）

  function isPageVisible() {
    return document.visibilityState !== "hidden";
  }

  /** 综合可见性：浏览器 tab 可见 AND pywebview 窗口可见 */
  function isAppVisible() {
    return isPageVisible() && appVisible;
  }

  /** 间隔规范化：非法/非正 -> fallback；下限 1000ms（AUDIT-WEB-007）。 */
  function normInterval(v, fallback) {
    var n = Number(v);
    if (!isFinite(n) || n <= 0) n = Number(fallback) || 10000;
    return Math.max(1000, n);
  }

  /** 任务是否属于当前页（未声明 pages 或尚未 setPage -> 恒真）。 */
  function inPages(t) {
    return !t.pages || !currentPage || t.pages.indexOf(currentPage) !== -1;
  }

  /** 任务是否应运行：已启动 且 未手动暂停 且 属于当前页。 */
  function effectiveActive(t) {
    return t.started && !t.paused && inPages(t);
  }

  function register(name, opts) {
    if (tasks.has(name)) return tasks.get(name); // 防重复注册（UI-023/要求 3）
    opts = opts || {};
    var t = {
      name: name,
      intervalMs: normInterval(opts.intervalMs, 10000),
      // 前台自适应：窗口可见时用更短的 visibleIntervalMs（可选），
      // 隐藏时回到 intervalMs——前台数据"实时感"，后台不浪费请求
      visibleIntervalMs: opts.visibleIntervalMs ? normInterval(opts.visibleIntervalMs, 1000) : null,
      run: opts.run,
      visibleOnly: !!opts.visibleOnly,
      // 1.5.0：页面作用域（C3）—— null=全局任务；数组=仅这些页面激活
      pages: (Array.isArray(opts.pages) && opts.pages.length) ? opts.pages.slice() : null,
      timer: 0,
      inFlight: false,
      pendingImmediate: false, // in-flight 期间收到立即刷新 -> 排队补跑（C2）
      started: false,
      paused: false,           // 手动暂停（pause()）
      runs: 0,
      lastRunAt: 0,
      lastError: null,
      consecutiveFailures: 0,
      seq: 0,                  // 每轮自增（传给 run(seq)，旧响应防覆盖）
    };
    tasks.set(name, t);
    return t;
  }

  /** 任务当前应使用的间隔：前台（窗口可见）优先短间隔。 */
  function currentInterval(t) {
    if (t.visibleIntervalMs && isAppVisible()) return t.visibleIntervalMs;
    return t.intervalMs;
  }

  function schedule(t) {
    clearTimeout(t.timer);
    t.timer = 0;
    if (!effectiveActive(t)) return; // 暂停/切页/未启动：不排计时器
    t.timer = setTimeout(function () {
      t.timer = 0;
      tick(t);
      // 自调度（某次失败不影响后续轮次；间隔每次按可见性重算）。
      // 本轮真正开跑（inFlight）时由 _done 负责续排，避免双计时器。
      if (t.timer === 0 && t.started && !t.inFlight) schedule(t);
    }, currentInterval(t));
  }

  /** 状态重同步：按当前 启动/暂停/页面 状态 决定停表或续表（幂等）。 */
  function resync(t) {
    if (!effectiveActive(t)) {
      clearTimeout(t.timer);
      t.timer = 0;
      return;
    }
    if (t.started && !t.timer && !t.inFlight) schedule(t);
  }

  function start(name) {
    var t = tasks.get(name);
    if (!t || t.started) return;
    t.started = true;
    schedule(t);
  }

  function startAll() {
    tasks.forEach(function (t, name) { start(name); });
  }

  /** 执行一轮（in-flight 守卫由调用方/tick 负责）。 */
  function runRound(t) {
    t.inFlight = true;
    t.seq += 1;
    t.lastRunAt = Date.now();
    t.runs += 1;
    // 完成时重排：若可见性/页面/暂停状态在本轮期间翻转，立即纠正
    // （幂等：resync/schedule 已处理的状态再走一遍无副作用）。
    function _done(err) {
      t.inFlight = false;
      if (err) {
        t.lastError = String((err && err.message) || err);
        t.consecutiveFailures += 1;
      } else {
        t.lastError = null;
        t.consecutiveFailures = 0;
      }
      if (!effectiveActive(t)) {
        clearTimeout(t.timer);
        t.timer = 0;
        return; // 暂停/切页：停表（resume/setPage 会重排）
      }
      if (t.pendingImmediate) {
        // in-flight 期间排队的立即刷新（C2）：补跑一次，再回到周期节奏
        t.pendingImmediate = false;
        runRound(t);
        return;
      }
      if (t.started) schedule(t);
    }
    try {
      var r = t.run(t.seq); // 1.5.0：run 收到自增 seq（旧响应防覆盖用）
      if (r && typeof r.then === "function") {
        // 单 .then(onF, onR)：成功/失败恰好一次 _done（不用 catch().then()
        // 链——那会让失败路径也走 then，_done 被调用两次）
        r.then(function () { _done(null); }, function (e) {
          // 调用方 run 内部已处理保留上次数据；这里兜底防 unhandled rejection
          console.warn("poll task failed:", t.name, e && e.message ? e.message : e);
          _done(e);
        });
      } else {
        _done(null);
      }
    } catch (e) {
      console.warn("poll task threw:", t.name, e && e.message ? e.message : e);
      _done(e);
    }
  }

  function tick(t) {
    if (!effectiveActive(t)) return;              // 等待期间被暂停/切页
    if (t.visibleOnly && !isAppVisible()) return; // 隐藏：跳过本轮（计时器继续）
    if (t.inFlight) return;                       // 不重叠（要求 4）
    runRound(t);
  }

  /** 回到前台/窗口重新可见：立即全量刷新一次（要求 6）。 */
  function refreshAllNow() {
    tasks.forEach(function (t) {
      if (!effectiveActive(t)) return; // 暂停/页面隐藏的任务不强制刷新
      if (t.inFlight) { t.pendingImmediate = true; return; } // C2：排队补跑
      runRound(t);
    });
  }

  /** 单任务立即刷新（in-flight 时排队）。未知任务 -> false。 */
  function refresh(name) {
    var t = tasks.get(name);
    if (!t) return false;
    if (t.inFlight) { t.pendingImmediate = true; return true; }
    runRound(t);
    return true;
  }

  /** 动态更新任务参数（要求 1/2：改间隔无需刷新页面，立即生效）。 */
  function update(name, patch) {
    var t = tasks.get(name);
    if (!t || !patch) return t || null;
    if (patch.intervalMs !== undefined) {
      t.intervalMs = normInterval(patch.intervalMs, t.intervalMs);
    }
    if (patch.visibleIntervalMs !== undefined) {
      t.visibleIntervalMs = patch.visibleIntervalMs
        ? normInterval(patch.visibleIntervalMs, 1000) : null;
    }
    if (patch.visibleOnly !== undefined) t.visibleOnly = !!patch.visibleOnly;
    if (patch.run) t.run = patch.run;
    if (patch.pages !== undefined) {
      t.pages = (Array.isArray(patch.pages) && patch.pages.length)
        ? patch.pages.slice() : null;
    }
    resync(t); // 立即按新参数重排计时器
    return t;
  }

  /** 重启任务：清状态、取消手动暂停、立即重排（in-flight 轮不中断）。 */
  function restart(name) {
    var t = tasks.get(name);
    if (!t) return null;
    clearTimeout(t.timer);
    t.timer = 0;
    t.paused = false;
    t.started = true;
    if (t.inFlight) t.pendingImmediate = true;
    schedule(t);
    return t;
  }

  /** 手动暂停（要求 7 配套：页面级/全局级停表）。 */
  function pause(name) {
    var t = tasks.get(name);
    if (!t) return false;
    t.paused = true;
    clearTimeout(t.timer);
    t.timer = 0;
    return true;
  }

  /** 恢复手动暂停（以 now+interval 重排，不追赶）。 */
  function resume(name) {
    var t = tasks.get(name);
    if (!t) return false;
    t.paused = false;
    if (t.started) schedule(t);
    return true;
  }

  /** 注销任务（清计时器 + 移出表）。 */
  function remove(name) {
    var t = tasks.get(name);
    if (!t) return false;
    clearTimeout(t.timer);
    tasks.delete(name);
    return true;
  }

  /**
   * 1.5.0：页面切换入口（LM.nav 调用）。不属于新页面的任务停表，
   * 属于新页面的已启动任务恢复计时（要求 5：页面切换正确处理任务）。
   * 同页重复调用无副作用。
   */
  function setPage(page) {
    var next = page || null;
    if (currentPage === next) return;
    currentPage = next;
    tasks.forEach(function (t) { resync(t); });
  }

  function getPage() { return currentPage; }

  /**
   * 可见性事件入口。source: 'browser'（document.visibilitychange）
   * 或 'app'（Python 桥 window.__lmSetVisible）。
   * 只有"变为可见"才触发立即刷新。
   */
  function onVisibilityChanged() {
    if (isAppVisible()) refreshAllNow();
  }

  function setAppVisible(v) {
    var was = isAppVisible();
    appVisible = !!v;
    if (!was && isAppVisible()) onVisibilityChanged();
    // 可见性翻转（双向）都要重排：前台切快间隔、后台切回长间隔
    if (was !== isAppVisible()) rescheduleAll();
  }

  /** 可见性翻转：重排所有任务（计时器停/续由 resync 统一决定）。 */
  function rescheduleAll() {
    tasks.forEach(function (t) { resync(t); });
  }

  function onBrowserVisibility() {
    onVisibilityChanged();
    rescheduleAll();
  }

  /* 初始化 browser 侧监听（一次） */
  var browserBound = false;
  function bindBrowserVisibility() {
    if (browserBound) return;
    browserBound = true;
    document.addEventListener("visibilitychange", onBrowserVisibility);
    // Python 桥（UI-024）
    window.__lmSetVisible = setAppVisible;
  }

  /**
   * 诊断：所有任务的运行状态（Timer Audit / 调度器审计用）。
   * 1.5.0：字段超集——旧字段（intervalMs/visibleOnly/inFlight/started）
   * 保持不变，新增 currentIntervalMs/pages/paused/runs/lastRunAt/
   * lastError/consecutiveFailures/seq/pendingImmediate/pageActive。
   */
  function audit() {
    var out = {};
    tasks.forEach(function (t, name) {
      out[name] = {
        intervalMs: t.intervalMs,
        currentIntervalMs: currentInterval(t),
        visibleOnly: t.visibleOnly,
        pages: t.pages,
        inFlight: t.inFlight,
        pendingImmediate: t.pendingImmediate,
        started: t.started,
        paused: t.paused,
        pageActive: inPages(t),
        runs: t.runs,
        lastRunAt: t.lastRunAt || null,
        lastError: t.lastError,
        consecutiveFailures: t.consecutiveFailures,
        seq: t.seq,
      };
    });
    return out;
  }

  /* ---- 1.5.0：旧响应防覆盖（spec §四.4，按 key 的序列守卫） ----
   * 用法（app.js/api.js 各数据域）：
   *   var my = LM.poll.nextSeq("status");
   *   api.status().then(function (d) {
   *     if (LM.poll.isStale("status", my)) return; // 已有更新的响应
   *     render(d);
   *   });
   */
  function nextSeq(key) {
    seqCounter[key] = (seqCounter[key] || 0) + 1;
    return seqCounter[key];
  }
  function isStale(key, seq) {
    return seqCounter[key] !== seq;
  }

  /* 连续失败容忍（1.2.1）：单次（<5 次连续）采集失败保留上一次成功的数据
   * 与状态、不提示；streakFail 连续第 5 次（含）起返回 true，调用方此时
   * 才切换失败态。streakOk 成功一次即清零。各数据源（llama/GPU/系统）共用。 */
  var failStreaks = {};
  var FAIL_THRESHOLD = 5;
  function streakFail(name) {
    failStreaks[name] = (failStreaks[name] || 0) + 1;
    return failStreaks[name] >= FAIL_THRESHOLD;
  }
  function streakOk(name) {
    failStreaks[name] = 0;
  }
  /** 只读检查（不计数）：渲染层判断"是否已达失败阈值"，计数统一由采集层做。 */
  function streakReached(name) {
    return (failStreaks[name] || 0) >= FAIL_THRESHOLD;
  }

  window.LM = window.LM || {};
  LM.poll = {
    register: register,
    start: start,
    startAll: startAll,
    update: update,
    restart: restart,
    refresh: refresh,
    refreshAllNow: refreshAllNow,
    pause: pause,
    resume: resume,
    remove: remove,
    setPage: setPage,
    getPage: getPage,
    setAppVisible: setAppVisible,
    isAppVisible: isAppVisible,
    bindBrowserVisibility: bindBrowserVisibility,
    audit: audit,
    nextSeq: nextSeq,
    isStale: isStale,
    streakFail: streakFail,
    streakOk: streakOk,
    streakReached: streakReached,
  };
})();