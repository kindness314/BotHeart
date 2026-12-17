/**
 * BotHeart 沙箱扩展面板桥接脚本（运行于 <iframe sandbox="allow-scripts"> 不透明源内）。
 *
 * 所有业务请求通过 postMessage 委托宿主面板代发，扩展代码无法触碰管理员令牌、Cookie、
 * localStorage 或宿主桌面桥接对象。
 */
(function () {
  "use strict";

  let reqSeq = 0;
  const pending = new Map();
  const resourceListeners = new Set();
  const cleanups = [];
  let currentTab = "status";
  let active = true;
  let currentAuthGen = 1;

  function postToHost(payload) {
    try {
      window.parent.postMessage(Object.assign({ __bhExt: 1 }, payload), "*");
    } catch (_) {}
  }

  function invoke(method, payload, timeoutMs) {
    return new Promise((resolve, reject) => {
      const id = ++reqSeq;
      const timer = setTimeout(() => {
        pending.delete(id);
        reject(new Error("扩展桥接请求超时"));
      }, timeoutMs || 20000);
      pending.set(id, { resolve, reject, timer });
      postToHost(Object.assign({ id, method }, payload || {}));
    });
  }

  function applyTheme(vars) {
    if (!vars || typeof vars !== "object") return;
    const root = document.documentElement;
    for (const [k, v] of Object.entries(vars)) {
      if (typeof k === "string" && k.startsWith("--") && typeof v === "string") {
        root.style.setProperty(k, v);
      }
    }
  }

  window.addEventListener("message", (event) => {
    if (event.source !== window.parent) return;
    const msg = event.data;
    if (!msg || msg.__bhExt !== 1) return;

    if (typeof msg.id === "number" && pending.has(msg.id)) {
      const slot = pending.get(msg.id);
      pending.delete(msg.id);
      clearTimeout(slot.timer);
      if (msg.ok) {
        slot.resolve(msg.data);
      } else {
        const err = new Error(String(msg.error || "扩展请求失败"));
        if (typeof msg.status === "number") err.status = msg.status;
        slot.reject(err);
      }
      return;
    }

    if (msg.event === "theme") {
      applyTheme(msg.vars);
    } else if (msg.event === "state") {
      if (typeof msg.tab === "string") currentTab = msg.tab;
      if (typeof msg.active === "boolean") active = msg.active;
    } else if (msg.event === "resource.changed") {
      for (const fn of resourceListeners) {
        try { fn(msg.detail); } catch (_) {}
      }
    } else if (msg.event === "dispose") {
      currentAuthGen += 1;
      while (cleanups.length) {
        const fn = cleanups.pop();
        try { fn(); } catch (_) {}
      }
    }
  });

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, (c) => (
      { "&": "&amp;", "<": "&lt;", ">": "&gt;", "\"": "&quot;", "'": "&#39;" }[c]
    ));
  }

  function reasonOf(e) {
    if (!e) return "未知错误";
    if (typeof e === "string") return e;
    return String(e.message || e.detail || e);
  }

  async function call(path, opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    const httpMethod = String(o.method || "GET").toUpperCase();
    const timeoutMs = (httpMethod === "GET" || httpMethod === "HEAD") ? 20000 : 120000;
    return invoke("ext.call", {
      path: String(path || ""),
      httpMethod,
      body: o.body !== undefined ? o.body : undefined,
    }, timeoutMs);
  }

  function toast(message, isError) {
    postToHost({ method: "ext.toast", message: String(message || ""), isError: Boolean(isError) });
  }

  async function uiConfirm(message, opts) {
    return Boolean(await invoke("ext.confirm", {
      message: String(message || ""),
      opts: opts && typeof opts === "object" ? opts : {},
    }, 120000));
  }

  function openConsole(id, title) {
    postToHost({ method: "ext.openConsole", extId: String(id || ""), title: String(title || "") });
  }

  function onResourceChanged(fn) {
    if (typeof fn !== "function") return () => {};
    resourceListeners.add(fn);
    return () => resourceListeners.delete(fn);
  }

  function registerCleanup(fn) {
    if (typeof fn === "function") cleanups.push(fn);
  }

  // 自动向宿主同步内容高度
  let lastH = 0;
  function reportHeight() {
    const root = document.getElementById("extRoot");
    const h = Math.max(
      root ? Math.ceil(root.scrollHeight + 16) : 0,
      document.body ? document.body.scrollHeight : 0,
      120
    );
    if (Math.abs(h - lastH) >= 4) {
      lastH = h;
      postToHost({ method: "ext.resize", height: h });
    }
  }
  if (typeof ResizeObserver === "function") {
    const ro = new ResizeObserver(reportHeight);
    window.addEventListener("DOMContentLoaded", () => {
      const target = document.getElementById("extRoot") || document.body;
      if (target) ro.observe(target);
      reportHeight();
    });
  }
  window.addEventListener("load", reportHeight);

  const apiObj = Object.freeze({
    call,
    api: call,
    esc,
    toast,
    uiConfirm,
    reasonOf,
    openConsole,
    onResourceChanged,
    getCurrentTab: () => currentTab,
    isActive: () => active,
    authGen: () => currentAuthGen,
    registerCleanup,
  });

  window.BH = apiObj;
  // 兼容既有扩展面板脚本引用（不暴露管理员令牌）
  window.BotHeartExt = apiObj;

  postToHost({ method: "ext.ready" });
})();
