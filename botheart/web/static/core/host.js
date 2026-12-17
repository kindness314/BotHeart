/**
 * BotHeart 统一宿主能力适配层（Phase 2 冻结契约）。
 *
 * 业务模块与扩展只能通过 window.BHHost 访问受限宿主能力，严禁直接依赖
 * window.pywebview / Wails / Tauri 私有对象，保证未来替换桌面壳时 Web 与 Hub 零改动。
 */
(function () {
  "use strict";

  let cachedInfo = null;

  async function getInfo() {
    if (cachedInfo) return cachedInfo;
    const bridge = window.pywebview && window.pywebview.api;
    if (bridge && typeof bridge.get_desktop_info === "function") {
      try {
        const info = await bridge.get_desktop_info();
        if (info && typeof info === "object") {
          cachedInfo = {
            mode: "desktop",
            bridge_version: Number(info.bridge_version || 1),
            desktop_version: String(info.desktop_version || "unknown"),
            capabilities: Array.isArray(info.capabilities) ? info.capabilities.map(String) : [],
          };
          return cachedInfo;
        }
      } catch (_) {}
    }
    if (bridge && typeof bridge.open_external_url === "function") {
      cachedInfo = {
        mode: "desktop",
        bridge_version: 1,
        desktop_version: "legacy",
        capabilities: ["external_url.open"],
      };
      return cachedInfo;
    }
    // 未检测到 pywebview 时不永久固化 browser 缓存，避免 pywebviewready 晚于 defer 脚本时错失桌面模式识别
    return {
      mode: "browser",
      bridge_version: 0,
      desktop_version: "",
      capabilities: [],
    };
  }

  async function hasCapability(cap) {
    const info = await getInfo();
    return info.capabilities.includes(String(cap || ""));
  }

  async function openExternal(url) {
    const target = String(url || "").trim();
    if (!target) return { ok: false, error: "链接为空" };
    let parsed;
    try {
      parsed = new URL(target);
    } catch (_) {
      return { ok: false, error: "外部链接格式无效" };
    }
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
      return { ok: false, error: "仅允许打开 http/https 外部链接" };
    }
    const bridge = window.pywebview && window.pywebview.api;
    if (bridge && typeof bridge.open_external_url === "function") {
      try {
        const res = await bridge.open_external_url(target);
        if (res && typeof res === "object") return res;
        return { ok: Boolean(res) };
      } catch (e) {
        return { ok: false, error: String(e) };
      }
    }
    window.open(target, "_blank", "noopener,noreferrer");
    return { ok: true };
  }

  async function reconnect() {
    const bridge = window.pywebview && window.pywebview.api;
    if (bridge && typeof bridge.reconnect === "function") {
      try {
        return await bridge.reconnect();
      } catch (e) {
        return { ok: false, error: String(e) };
      }
    }
    window.location.reload();
    return { ok: true };
  }

  function isDesktopSync() {
    return Boolean(window.__BH_DESKTOP_MODE__ || (window.pywebview && window.pywebview.api));
  }

  window.BHHost = {
    isDesktopSync,
    getInfo,
    hasCapability,
    openExternal,
    reconnect,
  };

  // Phase 2 安全收口：桌面薄壳模式下管理员令牌改由本地安全网关独占托管，自动清理历史残留的 localStorage 令牌
  function syncDesktopMode() {
    getInfo().then((info) => {
      if (info && info.mode === "desktop" && info.desktop_version !== "legacy") {
        window.__BH_DESKTOP_MODE__ = true;
        try { localStorage.removeItem("botheart_admin_token"); } catch (_) {}
        try { document.dispatchEvent(new CustomEvent("bh:desktop-mode")); } catch (_) {}
      }
    }).catch(() => {});
  }
  syncDesktopMode();
  window.addEventListener("pywebviewready", () => {
    cachedInfo = null;
    syncDesktopMode();
  });
})();
