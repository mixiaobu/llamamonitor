/* ============================================================
 TokenMonitor — API wrapper, 
 全应用唯一 fetch 入口：api.get / api.post / api.put。
 - AbortController 超时（默认 30s；不能无限挂）
 - HTTP 非 2xx -> ApiError{status, body}
 - JSON parse 失败 -> ApiError{parse:true}
 - 网络错误/超时 -> ApiError{network:true}
 所有轮询的"保留上次数据"策略在调用方处理（catch 后忽略），
 这里只负责把失败变成一致的错误对象（无 unhandled promise——
 调用方必须 catch 或 .catch，审计时检查）。
 ============================================================ */
(function () {
  "use strict";

  var DEFAULT_TIMEOUT_MS = 30000;

  function ApiError(url, info) {
    var e = new Error(info.message || url);
    e.name = "ApiError";
    e.url = url;
    e.status = info.status;
    e.body = info.body;
    e.network = !!info.network;
    e.parse = !!info.parse;
    return e;
  }

  /* 1.3.3 实时轮询默认超时（spec §21）：1s 节奏的 /api/realtime 用 ~2s 超时，
   绝不继承 30s 默认——慢响应拖住 1s 轮询节奏会让"实时"区块停更。 */
  var REALTIME_TIMEOUT_MS = 2000;

  /* 1.6 阶段五：请求计数器——总量+按端点分布（运行时排障用；跨页审计基线
   * 由 _live_test/poll_audit.py 的注入 fetch 包装器承担，两者互补）。 */
  var _reqCount = { total: 0, byUrl: {} };
  function clearRequestCount() { _reqCount.total = 0; _reqCount.byUrl = {}; }

  async function request(method, url, body, timeoutMs) {
    _reqCount.total++;
    var _p = String(url).split("?")[0];
    _reqCount.byUrl[_p] = (_reqCount.byUrl[_p] || 0) + 1;
    var ctrl = new AbortController();
    var timer = setTimeout(function () { ctrl.abort(); }, timeoutMs || DEFAULT_TIMEOUT_MS);
    try {
      var opts = { signal: ctrl.signal };
      if (method === "GET") {
        /* 1.3.3 §20：前端 GET 一律 no-store——实时数据（/api/realtime 1s 轮询
         等）绝不允许被浏览器/中间代理缓存，否则"实时"区块会停更。 */
        opts.cache = "no-store";
      }
      if (method !== "GET") {
        opts.method = method;
        opts.headers = { "Content-Type": "application/json" };
        opts.body = JSON.stringify(body === undefined ? {} : body);
      }
      var res;
      try {
        res = await fetch(url, opts);
      } catch (e) {
        var timedOut = e && e.name === "AbortError";
        throw ApiError(url, { network: true, message: timedOut ? "timeout after " + (timeoutMs || DEFAULT_TIMEOUT_MS) + "ms" : "network error" });
      }
      var data = null;
      var text;
      try {
        text = await res.text();
        data = text ? JSON.parse(text) : null;
      } catch (e) {
        if (!res.ok) {
          throw ApiError(url, { status: res.status, message: "HTTP " + res.status, body: { raw: text } });
        }
        throw ApiError(url, { status: res.status, parse: true, message: "invalid JSON" });
      }
      if (!res.ok) {
        throw ApiError(url, { status: res.status, message: "HTTP " + res.status, body: data });
      }
      return data;
    } finally {
      clearTimeout(timer);
    }
  }

  /* 本地（loopback）客户端判定。/api/config、/api/update/* 等端点按
 安全模型只允许 127.0.0.1/::1——手机走局域网 IP 访问必得 403。
 远程客户端用 isLocal 提前跳过这些请求（网络面板零 403），本机行为不变。
 REL-1.0.0-002：web.host=0.0.0.0 时桌面窗口加载 URL 的 hostname 是 "0.0.0.0"
 （bind-any，等价本机）——此前未列入 → 本机桌面窗口被误判为远程，
 「设置」导航入口被隐藏、loopback-only 请求被跳过。0.0.0.0 归入本机。 */
  function isLocal() {
    var h = (location.hostname || "").toLowerCase();
    return h === "127.0.0.1" || h === "localhost" || h === "::1" || h === "[::1]" || h === "0.0.0.0";
  }

  window.LM = window.LM || {};
  LM.api = {
    ApiError: ApiError,
    isLocal: isLocal,
    REALTIME_TIMEOUT_MS: REALTIME_TIMEOUT_MS,
    get: function (url, timeoutMs) { return request("GET", url, undefined, timeoutMs); },
    /* 1.3.3：实时轮询专用（§21）——默认 2s 超时（不继承 30s），no-store；
     性能页等 1s 节奏区块必须走这里。 */
    realtime: function (url, timeoutMs) {
      return request("GET", url, undefined, timeoutMs || REALTIME_TIMEOUT_MS);
    },
    post: function (url, body, timeoutMs) { return request("POST", url, body, timeoutMs); },
    put: function (url, body, timeoutMs) { return request("PUT", url, body, timeoutMs); },
    requestCount: function () { return { total: _reqCount.total, byUrl: _reqCount.byUrl }; },
    clearRequestCount: clearRequestCount,
  };
})();
