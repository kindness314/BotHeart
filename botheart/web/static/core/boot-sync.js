/**
 * 全局多端状态同步启动器（SSE /api/sync/events）。
 *
 * 与功能中心解耦：无论用户停留在 17 屏中的哪一屏，全局仅维护一条 SSE 连接，
 * 通过 document 上的 bh:resourcechanged / bh:syncstate 事件分发给所有页面模块。
 */
import { createSyncClient } from "./sync.js";

const STATE_TEXT = {
  connected: "实时同步：已连接",
  reconnecting: "实时同步：重连中…",
  paused: "实时同步：后台暂停",
  offline: "实时同步：未连接",
};

function bootGlobalSync() {
  const P = () => window.BHPanel;
  if (!P() || typeof P().fetchRaw !== "function") return;

  let currentState = "offline";
  const applyBadge = (st) => {
    currentState = st;
    const badge = document.getElementById("fcSyncBadge");
    if (badge) badge.textContent = STATE_TEXT[st] || st;
    document.dispatchEvent(new CustomEvent("bh:syncstate", { detail: { state: st, text: STATE_TEXT[st] || st } }));
  };

  const client = createSyncClient({
    fetchStream: (path, init) => P().fetchRaw(path, init),
    onState: applyBadge,
    onEvent(ev) {
      if (!ev || ev.type !== "resource.changed") return;
      document.dispatchEvent(new CustomEvent("bh:resourcechanged", { detail: ev }));
    },
  });

  window.BHSync = Object.freeze({
    restart: () => client.restart(),
    stop: () => client.stop(),
    getState: () => currentState,
  });

  document.addEventListener("bh:authchanged", () => {
    client.restart();
  });

  client.start();
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", bootGlobalSync, { once: true });
} else {
  bootGlobalSync();
}
