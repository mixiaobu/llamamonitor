/* ============================================================
  TokenMonitor — 性能分析页（1.4.0）
  配置档案（perf_config_profiles）+ 请求级长期历史（perf_requests）
  + 两档案参数对比 + 性能报告（Markdown 导出）。

  数据源：GET /api/perf/configs、GET /api/perf/requests；
  编辑元数据：PUT /api/perf/configs/{id}/meta（loopback-only）。

  口径说明（与后端 strata_perf.py 一致）：
  - 请求历史按 start_ts 倒序；profile_id 为按 start_ts 回退映射的
    配置档案（无法确定 = null，显示"未知配置"）。
  - 草稿接受率 = sum(drafts_accepted)/sum(drafts_offered)（跨请求加权，
    不是各请求接受率的算术平均）。
  - 对比表只列**两份档案都声明过的键**中值不同者 + 单侧缺失键（标"—"）。
  ============================================================ */
(function () {
  "use strict";

  function $(id) { return document.getElementById(id); }

  var RANGES = [
    { value: "24h", label: "24 小时" },
    { value: "7d", label: "7 天" },
    { value: "30d", label: "30 天" },
    { value: "all", label: "全部" },
  ];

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

  var state = {
    bound: false,
    range: "7d",
    configs: [],
    requests: [],
    total: 0,
    offset: 0,
    limit: 200,
    profileFilter: "",
    compare: [],
    loading: false,
    editing: null, // { id, field: "name"|"note" } 内联编辑态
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

  function esc(s) {
    return String(s === null || s === undefined ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function rangeStart() {
    if (state.range === "all") return null;
    var hours = { "24h": 24, "7d": 168, "30d": 720 };
    return Date.now() / 1000 - (hours[state.range] || 168) * 3600;
  }

  /* ---------- 数据加载 ---------- */

  function loadConfigs() {
    return LM.api.get("/api/perf/configs").then(function (data) {
      state.configs = (data && data.configs) || [];
    }).catch(function () {
      state.configs = [];
    });
  }

  function loadRequests(reset) {
    if (reset) { state.offset = 0; state.requests = []; }
    var url = "/api/perf/requests?limit=" + state.limit + "&offset=" + state.offset;
    var start = rangeStart();
    if (start !== null) url += "&start=" + start;
    if (state.profileFilter) url += "&profile_id=" + encodeURIComponent(state.profileFilter);
    return LM.api.get(url).then(function (data) {
      state.total = (data && data.total) || 0;
      var rows = (data && data.requests) || [];
      if (reset) state.requests = rows;
      else state.requests = state.requests.concat(rows);
    }).catch(function () {
      if (reset) { state.requests = []; state.total = 0; }
    });
  }

  function refresh() {
    if (state.loading) return Promise.resolve();
    state.loading = true;
    return Promise.all([loadConfigs(), loadRequests(true)]).then(function () {
      state.loading = false;
      renderAll();
    }, function () {
      state.loading = false;
      renderAll();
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

  /* ---------- 渲染：对比 ---------- */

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
    wrap.innerHTML =
      '<table class="table-daily"><thead><tr><th>参数</th><th>A</th><th>B</th></tr></thead><tbody>'
      + (rows || '<tr><td colspan="3">两份档案参数完全一致</td></tr>')
      + "</tbody></table>"
      + '<div class="stat-hint">差异参数 ' + diffs + " 项（仅列出值不同者）。</div>";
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
        + "</tr>";
    });
    wrap.innerHTML =
      '<table class="table-daily"><thead><tr>'
      + "<th>开始时间</th><th>配置</th><th>时长</th><th>结束</th>"
      + "<th>Prompt（新/缓存）</th><th>输出</th><th>Decode tok/s</th>"
      + "<th>首 Token</th><th>排队</th><th>草稿接受</th><th>命中率</th>"
      + "</tr></thead><tbody>" + rows + "</tbody></table>";
    if (hint) {
      hint.textContent = "共 " + state.total + " 条，已显示 " + state.requests.length + " 条。";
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
  }

  /* ---------- 报告 ---------- */

  function aggregate(rows) {
    var agg = {
      n: rows.length,
      decode: 0, decodeN: 0,
      ttft: 0, ttftN: 0,
      queue: 0, queueN: 0,
      offered: 0, accepted: 0,
      hit: 0, hitN: 0,
      out: 0, promptNew: 0,
    };
    rows.forEach(function (r) {
      if (r.decode_tok_s !== null && r.decode_tok_s !== undefined) { agg.decode += Number(r.decode_tok_s); agg.decodeN++; }
      if (r.first_token_s !== null && r.first_token_s !== undefined) { agg.ttft += Number(r.first_token_s); agg.ttftN++; }
      if (r.queue_s !== null && r.queue_s !== undefined) { agg.queue += Number(r.queue_s); agg.queueN++; }
      if (r.drafts_offered) { agg.offered += Number(r.drafts_offered); agg.accepted += Number(r.drafts_accepted || 0); }
      if (r.hit_rate !== null && r.hit_rate !== undefined) { agg.hit += Number(r.hit_rate); agg.hitN++; }
      agg.out += Number(r.output_tokens || 0);
      agg.promptNew += Number(r.prompt_new || 0);
    });
    return agg;
  }

  function buildReport() {
    var lines = [];
    var now = new Date();
    lines.push("# TokenMonitor 性能报告");
    lines.push("");
    lines.push("- 生成时间：" + fmtTs(now.getTime() / 1000, true));
    lines.push("- 时间范围：" + (state.range === "all" ? "全部历史" : state.range));
    lines.push("- 请求数：" + state.total);
    lines.push("");
    lines.push("## 配置档案");
    lines.push("");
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
    lines.push("## 请求聚合（当前范围）");
    lines.push("");
    // 按 profile 分组聚合
    var groups = {};
    state.requests.forEach(function (r) {
      var key = r.profile_id === null || r.profile_id === undefined ? "unknown" : String(r.profile_id);
      if (!groups[key]) groups[key] = [];
      groups[key].push(r);
    });
    lines.push("| 配置 | 请求数 | 平均 Decode tok/s | 平均首 Token s | 平均排队 s | 草稿接受率 | 平均命中率 | 输出 Token |");
    lines.push("| --- | --- | --- | --- | --- | --- | --- | --- |");
    Object.keys(groups).forEach(function (key) {
      var rows = groups[key];
      var a = aggregate(rows);
      lines.push("| " + (key === "unknown" ? "未知配置" : profileName(Number(key)))
        + " | " + a.n
        + " | " + (a.decodeN ? (a.decode / a.decodeN).toFixed(1) : "—")
        + " | " + (a.ttftN ? (a.ttft / a.ttftN).toFixed(2) : "—")
        + " | " + (a.queueN ? (a.queue / a.queueN).toFixed(2) : "—")
        + " | " + (a.offered ? (a.accepted / a.offered * 100).toFixed(1) + "%" : "—")
        + " | " + (a.hitN ? (a.hit / a.hitN * 100).toFixed(1) + "%" : "—")
        + " | " + a.out + " |");
    });
    lines.push("");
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
      .replace(/`([^`]+)`/g, "<code>$1</code>")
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

  function renderAll() {
    renderConfigs();
    renderCompare();
    renderProfileFilter();
    renderRequests();
    renderReport();
  }

  function bind() {
    if (state.bound) return;
    state.bound = true;
    if (LM.ui && LM.ui.segmented) {
      LM.ui.segmented($("perfRange"), RANGES, state.range, function (v) {
        state.range = v;
        refresh();
      });
    }
    var rb = $("perfRefreshBtn");
    if (rb) rb.addEventListener("click", function () { refresh(); });
    var pf = $("perfProfileFilter");
    if (pf) pf.addEventListener("change", function () {
      state.profileFilter = pf.value;
      loadRequests(true).then(renderRequests);
    });
    var mb = $("perfMoreBtn");
    if (mb) mb.addEventListener("click", function () {
      state.offset += state.requests.length;
      loadRequests(false).then(renderRequests);
    });
    var eb = $("perfExportBtn");
    if (eb) eb.addEventListener("click", exportReport);
    var cb = $("perfCsvBtn");
    if (cb) cb.addEventListener("click", function () {
      // 遵守当前时间范围 + 档案筛选（与请求历史一致）；后端 UTF-8 BOM，Excel 直开
      var url = "/api/perf/requests.csv?";
      var start = rangeStart();
      if (start !== null) url += "start=" + start;
      if (state.profileFilter) {
        url += (start !== null ? "&" : "") + "profile_id=" + encodeURIComponent(state.profileFilter);
      }
      window.location.href = url;
      LM.ui.toast("CSV 导出已开始", "success");
    });
  }

  function show() {
    bind();
    refresh();
  }

  window.LM = window.LM || {};
  LM.perf = { show: show, refresh: refresh };
})();