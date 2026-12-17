/**
 * BotHeart 前端请求客户端、轮询器与按需脚本懒加载模块（ES Module，C2/C3）。
 */

export const TAB_CLIENT_ID = "web:" + Math.random().toString(36).slice(2, 10);

const scriptPromises = new Map();

export function resolveStaticUrl(relPath) {
  const base = document.documentElement?.dataset?.releaseBase || "/static/";
  const cleanBase = base.endsWith("/") ? base : base + "/";
  const cleanRel = String(relPath || "").replace(/^\/+/, "");
  return cleanBase + cleanRel;
}

export function loadScriptOnce(relPath) {
  const key = String(relPath || "").replace(/^\/+/, "");
  if (!key) return Promise.reject(new Error("脚本路径为空"));
  if (scriptPromises.has(key)) return scriptPromises.get(key);
  const promise = new Promise((resolve, reject) => {
    const s = document.createElement("script");
    s.src = resolveStaticUrl(key);
    s.async = true;
    s.onload = () => resolve();
    s.onerror = () => {
      scriptPromises.delete(key);
      reject(new Error("脚本加载失败：" + key));
    };
    document.head.appendChild(s);
  });
  scriptPromises.set(key, promise);
  return promise;
}

export function createApiClient({ readAuthHeader, onUnauthorized }) {
  async function api(
    path,
    options = {},
    { background = false, timeoutMs = (options.method && options.method !== "GET" ? 120000 : 20000) } = {}
  ) {
    const headers = Object.assign({}, options.headers || {});
    const authHdr = typeof readAuthHeader === "function" ? readAuthHeader() : "";
    if (authHdr) headers["Authorization"] = authHdr;
    const method = String(options.method || "GET").toUpperCase();
    if (method !== "GET" && method !== "HEAD" && !headers["X-BH-Client-Id"]) {
      headers["X-BH-Client-Id"] = TAB_CLIENT_ID;
    }
    if (options.body !== undefined && !(options.body instanceof FormData)) {
      headers["Content-Type"] = "application/json";
      options = Object.assign({}, options, { body: JSON.stringify(options.body) });
    }
    const timeout = timeoutMs > 0 ? AbortSignal.timeout(timeoutMs) : null;
    const activeSignal = timeout && options.signal ? AbortSignal.any([options.signal, timeout]) : options.signal || timeout;
    try {
      const resp = await fetch(path, Object.assign({ credentials: "same-origin" }, options, { headers, signal: activeSignal }));
      if (resp.status === 401) {
        if (!background && !activeSignal?.aborted && typeof onUnauthorized === "function") onUnauthorized();
        const err = new Error("未授权，请先登录");
        err.unauthorized = true;
        err.status = resp.status;
        throw err;
      }
      if (!resp.ok) {
        let detail = resp.status + " " + resp.statusText;
        try {
          const j = await resp.json();
          if (j && j.detail) detail = typeof j.detail === "string" ? j.detail : JSON.stringify(j.detail);
        } catch (e) {
          if (activeSignal?.aborted) throw e;
        }
        const err = new Error(detail);
        err.status = resp.status;
        throw err;
      }
      const text = await resp.text();
      return text ? JSON.parse(text) : null;
    } catch (e) {
      if (activeSignal?.reason?.name === "TimeoutError") {
        throw new Error(options.method && options.method !== "GET" ? "请求超时，结果未确认" : "请求超时");
      }
      throw e;
    }
  }

  function fetchRaw(path, init = {}) {
    const url = String(path || "");
    if (!url.startsWith("/api/")) {
      return Promise.reject(new Error("仅允许访问同源 /api/ 路径"));
    }
    const headers = Object.assign({}, init.headers || {});
    const authHdr = typeof readAuthHeader === "function" ? readAuthHeader() : "";
    if (authHdr && !headers.Authorization) headers.Authorization = authHdr;
    return fetch(url, Object.assign({ credentials: "same-origin" }, init, { headers }));
  }

  return { api, fetchRaw };
}

export function startPoller({ fn, intervalMs, deadlineMs, onTimeout, onUnauthorized, immediate = false }) {
  const deadline = deadlineMs == null ? Infinity : Date.now() + deadlineMs;
  let stopped = false;
  let timer;
  let deadlineTimer;
  let request;

  function stop() {
    stopped = true;
    clearTimeout(timer);
    clearTimeout(deadlineTimer);
    request?.abort();
  }

  function expire() {
    if (stopped) return;
    stop();
    onTimeout?.();
  }

  async function tick() {
    if (stopped) return;
    if (Date.now() >= deadline) {
      expire();
      return;
    }
    if (!document.hidden) {
      request = new AbortController();
      const controller = request;
      const requestTimer = setTimeout(() => controller.abort(new DOMException("请求超时", "TimeoutError")), 10000);
      try {
        await fn(controller.signal);
      } catch (e) {
        if (!stopped && !controller.signal.aborted && e?.unauthorized) {
          stop();
          onUnauthorized?.();
        }
      } finally {
        clearTimeout(requestTimer);
        request = null;
      }
    }
    if (!stopped) timer = setTimeout(tick, intervalMs);
  }

  if (deadlineMs != null) deadlineTimer = setTimeout(expire, deadlineMs);
  timer = setTimeout(tick, immediate ? 0 : intervalMs);
  return { stop };
}

window.BHCoreAPI = Object.freeze({
  TAB_CLIENT_ID,
  resolveStaticUrl,
  loadScriptOnce,
  createApiClient,
  startPoller,
});
