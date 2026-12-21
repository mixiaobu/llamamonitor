/* ============================================================
 TokenMonitor — Formatters, 
 全应用唯一格式化入口。单位规范：
 Tokens: K/M/G/T（1024 进位：1K=1024、1M=1048576，§12-①）；tooltip 原始值带千分位
 Memory: MiB / GiB
 Power: W；Energy: Wh / kWh
 Temperature: °C；Duration: ms / s / m / h / d
 所有函数 null/undefined/NaN 安全（返回 "--"，除非说明）。
 ============================================================ */
(function () {
  "use strict";

  var NA = "--";

  function isBad(v) {
    return v === null || v === undefined || (typeof v === "number" && isNaN(v));
  }

  /**
 * Token 紧凑格式（§12-① 统一 1024 进位）：1024 -> 1K，1536 -> 1.5K，
 * 4096 -> 4K，1048576 -> 1M，1073741824 -> 1G，1099511627776 -> 1T。
 * 与 desktop.py _format_tokens 同表同语义；DB/API/计算保持精确整数，
 * 本函数只负责展示缩写。
 *
 * AUDIT-1.1.1 BUG-1111-004：最多 2 位有效小数并**去除尾零**（1.00K->1K、
 * 1.20K->1.2K、1.23K->1.23K）。§12-①：小数一律 **floor**（不四舍五入）——
 * 1048575（不足 1M 阈值）显示 1023.99K，绝不因格式化造成「满载」假象。
 */
  function formatTokenCount(v) {
    if (isBad(v)) return NA;
    v = Number(v);
    var neg = v < 0 ? "-" : "";
    var a = Math.abs(v);
    var compact = function (n) {
      // floor 到 2 位小数后去尾零：1.00->"1"，1.20->"1.2"，1.23->"1.23"
      var floored = Math.floor(n * 100) / 100;
      return floored.toFixed(2).replace(/\.?0+$/, "");
    };
    if (a >= 1099511627776) return neg + compact(a / 1099511627776) + "T";
    if (a >= 1073741824) return neg + compact(a / 1073741824) + "G";
    if (a >= 1048576) return neg + compact(a / 1048576) + "M";
    if (a >= 1024) return neg + compact(a / 1024) + "K";
    return neg + String(Math.round(a));
  }

  /** Token 原始值（tooltip，8,324,129） */
  function formatTokenCountFull(v) {
    if (isBad(v)) return NA;
    return Math.round(Number(v)).toLocaleString("en-US");
  }

  /** 上下文占用百分比（§12-⑥ 统一计算源）：used/limit×100，上限 100；
   *  limit 缺失/≤0 或 used 缺失 → NA。全整数除法——32768/1048576 =
   *  3.125；显示位数由调用方决定（formatPercent）。 */
  function ctxPercent(used, limit) {
    if (isBad(used) || isBad(limit)) return NA;
    var l = Number(limit);
    if (l <= 0) return NA;
    return Math.min(100, (Number(used) / l) * 100);
  }

  /** 上下文预警级别（§12-⑥ 统一阈值）：≥95 crit / ≥85 warn / 其余 ok；
   *  NA → ok（不标色）。概览进度条与性能页 Slot 表共用。 */
  function ctxLevel(pct) {
    if (isBad(pct)) return "ok";
    var p = Number(pct);
    return p >= 95 ? "crit" : (p >= 85 ? "warn" : "ok");
  }

  /** §12-③：上下文使用率显示文本——仅 used>=limit 才显「100%」；接近上限时
   *  floor 到 2 位小数（99.99%），防 toFixed 舍入造成满载假象
   *  （1048575/1048576 旧显 100.0%）。缺失/limit<=0 → NA。 */
  function formatCtxPct(used, limit) {
    var p = ctxPctFloor(used, limit);
    if (p === NA || p == null) return NA;
    if (p >= 100) return "100%";
    return p.toFixed(2).replace(/\.?0+$/, "") + "%";
  }

  /** §12-R2 ⑤：上下文使用率（数值，floor 到 2 位小数）——文本（formatCtxPct）
   *  与进度条宽度（barWidth/--ctx-pct）共用此截断，根除文本 99.99% 而进度条
   *  toFixed 舍入成 100.0% 的满载假象。仅 used>=limit 才返回 100；缺失/limit<=0 → NA。 */
  function ctxPctFloor(used, limit) {
    if (isBad(used) || isBad(limit)) return NA;
    var u = Number(used), l = Number(limit);
    if (l <= 0) return NA;
    if (u >= l) return 100;
    return Math.floor((u / l) * 100 * 100) / 100;
  }

  /** 字节：B / KB / MB / GB（1024） */
  function formatBytes(n) {
    if (isBad(n)) return NA;
    var units = ["B", "KB", "MB", "GB", "TB"];
    var i = 0;
    var v = Number(n);
    while (v >= 1024 && i < units.length - 1) {
      v /= 1024;
      i++;
    }
    return v.toFixed(v >= 100 || i === 0 ? 0 : 1) + " " + units[i];
  }

  /** 内存：MiB / GiB */
  function formatMemory(bytes) {
    if (isBad(bytes)) return NA;
    var v = Number(bytes) / (1024 * 1024);
    if (v >= 1024) return (v / 1024).toFixed(1) + " GiB";
    return v.toFixed(0) + " MiB";
  }

  /** VRAM（后端给 MB）：x.x / y.y GiB */
  function formatVramMb(usedMb, totalMb) {
    if (isBad(usedMb) || isBad(totalMb)) return NA;
    return (usedMb / 1024).toFixed(1) + " / " + (totalMb / 1024).toFixed(1) + " GiB";
  }

  /** 百分比：1 位小数 + % */
  function formatPercent(v, digits) {
    if (isBad(v)) return NA;
    return Number(v).toFixed(digits === undefined ? 1 : digits) + "%";
  }

  /** 比率 0-1 -> 百分比 */
  function formatRatio(ratio) {
    if (isBad(ratio)) return NA;
    return (Number(ratio) * 100).toFixed(1) + "%";
  }

  /** TPS：1 位小数 */
  function formatTps(v) {
    if (isBad(v)) return NA;
    return Number(v).toFixed(1);
  }

  /** 功率：W（<1000）/ kW */
  function formatPower(w) {
    if (isBad(w)) return NA;
    var v = Number(w);
    if (Math.abs(v) >= 1000) return (v / 1000).toFixed(2) + " kW";
    return v.toFixed(0) + " W";
  }

  /** 能量：Wh / kWh（输入 Wh） */
  function formatEnergy(wh) {
    if (isBad(wh)) return NA;
    var v = Number(wh);
    if (Math.abs(v) >= 1000) return (v / 1000).toFixed(2) + " kWh";
    return v.toFixed(0) + " Wh";
  }

  /** 温度：°C */
  function formatTemp(c) {
    if (isBad(c)) return NA;
    return Number(c).toFixed(0) + " \u00B0C";
  }

  /** 时长（秒输入，中文）：8秒 / 1分5秒 / 2小时3分 / 2天3小时（§224-231 时间格式） */
  function formatDuration(sec) {
    sec = Math.max(0, Math.round(Number(sec) || 0));
    if (sec < 60) return sec + "秒";
    var m = Math.floor(sec / 60), s = sec % 60;
    if (sec < 3600) return (s > 0 ? m + "分" + s + "秒" : m + "分");
    var h = Math.floor(sec / 3600), mm = Math.floor((sec % 3600) / 60);
    if (sec < 86400) return (mm > 0 ? h + "小时" + mm + "分" : h + "小时");
    var d = Math.floor(sec / 86400), hh = Math.floor((sec % 86400) / 3600);
    return (hh > 0 ? d + "天" + hh + "小时" : d + "天");
  }

  /** 相对时间（中文）。1.1.3 §33：≤5s 显示"刚刚"（避免"2秒前/3秒前"每轮跳动），
  6-59s 才 X 秒前。1.6 审查修复：统一阶梯 刚刚/X 秒前/X 分钟前/X 小时前/昨天/
  X 天前/无可用数据——输出已自带"前"，调用方不得再拼接（旧版调用点又拼"前"，
  出现"24 分钟前前"/"35 秒前前"）。 */
  function formatAgo(sec) {
    if (isBad(sec)) return "无可用数据";
    sec = Number(sec);
    if (sec < 5) return "刚刚";
    if (sec < 60) return Math.round(sec) + " 秒前";
    if (sec < 3600) return Math.round(sec / 60) + " 分钟前";
    if (sec < 86400) return Math.max(1, Math.round(sec / 3600)) + " 小时前";
    if (sec < 172800) return "昨天";
    return Math.round(sec / 86400) + " 天前";
  }

  function pad2(n) {
    return String(n).padStart(2, "0");
  }

  /** epoch 秒 -> 本地 HH:MM:SS */
  function formatTime(epoch) {
    if (!epoch) return NA;
    var d = new Date(Number(epoch) * 1000);
    return pad2(d.getHours()) + ":" + pad2(d.getMinutes()) + ":" + pad2(d.getSeconds());
  }

  /** epoch 秒 -> 本地 HH:MM（图表横轴） */
  function formatHM(epoch) {
    var d = new Date(Number(epoch) * 1000);
    return pad2(d.getHours()) + ":" + pad2(d.getMinutes());
  }

  /** epoch 秒 -> 本地完整日期时间 */
  function formatDateTime(epoch) {
    if (!epoch) return NA;
    return new Date(Number(epoch) * 1000).toLocaleString();
  }

  /** epoch 秒 -> 紧凑时间（表格/列表用，保证单行）：
 与今天同天只显示 HH:MM:SS，否则 MM-DD HH:MM。完整值可放 title。 */
  function formatClock(epoch) {
    if (!epoch) return NA;
    var d = new Date(Number(epoch) * 1000);
    var now = new Date();
    var sameDay = d.getFullYear() === now.getFullYear() &&
                  d.getMonth() === now.getMonth() &&
                  d.getDate() === now.getDate();
    if (sameDay) return formatTime(epoch);
    return pad2(d.getMonth() + 1) + "-" + pad2(d.getDate()) + " " +
           pad2(d.getHours()) + ":" + pad2(d.getMinutes());
  }

  /** 普通数字（千分位） */
  function formatNumber(v) {
    if (isBad(v)) return NA;
    return Number(v).toLocaleString("en-US");
  }

  /** 整数或 -- */
  function formatInt(v) {
    if (isBad(v)) return NA;
    return String(Math.round(Number(v)));
  }

  window.LM = window.LM || {};
  LM.fmt = {
    NA: NA,
    isBad: isBad,
    formatTokenCount: formatTokenCount,
    formatTokenCountFull: formatTokenCountFull,
    ctxPercent: ctxPercent,
    ctxLevel: ctxLevel,
    formatCtxPct: formatCtxPct,
    ctxPctFloor: ctxPctFloor,
    formatBytes: formatBytes,
    formatMemory: formatMemory,
    formatVramMb: formatVramMb,
    formatPercent: formatPercent,
    formatRatio: formatRatio,
    formatTps: formatTps,
    formatPower: formatPower,
    formatEnergy: formatEnergy,
    formatTemp: formatTemp,
    formatDuration: formatDuration,
    formatAgo: formatAgo,
    formatTime: formatTime,
    formatHM: formatHM,
    formatDateTime: formatDateTime,
    formatClock: formatClock,
    formatNumber: formatNumber,
    formatInt: formatInt,
    pad2: pad2,
  };
})();
