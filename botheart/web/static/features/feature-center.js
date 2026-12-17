/**
 * BotHeart Web「功能中心」原生 ES Module 控制器（Phase 1）。
 *
 * 职责：
 * - 在「运行状态」页底部 #extPanelsHost 提供精简的功能入口概览（含异步健康点，点击直达功能中心）；
 * - 在独立一级页「功能中心」（#page-features）提供二级扩展菜单，隔离渲染：
 *   - custom 表面：受控注入 HTML + 脚本，切扩展/离页/切身份自动跑完清理回调；
 *   - declarative 表面：调用 declarative-card.js 复用 Android 同一套声明式语义契约；
 * - 订阅 core/sync.js 的 resource.changed 失效流，实现跨终端操作实时刷新。
 */
import { createSyncClient } from "../core/sync.js";
import { mountDeclarativeCard } from "./declarative-card.js";

function P() {
  return window.BHPanel;
}

const $ = (sel) => document.querySelector(sel);

const CATEGORY_LABELS = {
  monitor: "监控",
  automation: "自动化",
  tools: "工具",
  nodes: "节点",
};

const RUNTIME_BADGE = {
  healthy: { text: "在线", color: "var(--ok, #2e9e6f)" },
  degraded: { text: "告警", color: "var(--warn, #e0a800)" },
  unavailable: { text: "离线", color: "var(--danger)" },
  error: { text: "异常", color: "var(--danger)" },
  disabled: { text: "未启用", color: "var(--muted, #888)" },
  unknown: { text: "已加载", color: "var(--muted, #888)" },
};

let catalog = [];
let runtimeMap = new Map();
let activeExtId = "";
let activeSurfaceMode = "auto"; // "auto" | "custom" | "declarative"
let authGen = 0;
let catalogSeq = 0;
let runtimeSeq = 0;
let mountSeq = 0;
const activeCleanups = [];
let activeDeclarativeHandle = null;

let activeFramePost = null;

function isAllowedExtPath(extId, rawPath) {
  const p = String(rawPath || "").trim();
  if (!p || p.includes("://") || p.includes("\\") || p.includes("..")) return false;
  return p.startsWith(`/api/ext/${extId}/`) || p.startsWith(`/api/extensions/${extId}/`);
}

function collectThemeVars() {
  const cs = getComputedStyle(document.documentElement);
  const keys = [
    "--bg", "--bg-card", "--bg-input", "--border", "--text", "--fg-hi", "--fg-dim",
    "--muted", "--theme", "--human", "--ok", "--warn", "--danger", "--sans", "--mono",
  ];
  const out = {};
  for (const k of keys) {
    const v = cs.getPropertyValue(k).trim();
    if (v) out[k] = v;
  }
  return out;
}

function runActiveCleanups() {
  activeFramePost = null;
  if (activeDeclarativeHandle) {
    try { activeDeclarativeHandle.dispose(); } catch (_) {}
    activeDeclarativeHandle = null;
  }
  while (activeCleanups.length) {
    const fn = activeCleanups.pop();
    try { if (typeof fn === "function") fn(); } catch (_) {}
  }
}

function makeDot(status) {
  const info = RUNTIME_BADGE[status] || RUNTIME_BADGE.unknown;
  const dot = document.createElement("span");
  dot.className = "fc-dot is-" + String(status || "unknown");
  dot.title = info.text;
  return dot;
}

function badgeClassFor(status) {
  if (status === "healthy") return "badge badge-ok";
  if (status === "degraded") return "badge badge-warn";
  if (status === "unavailable" || status === "error") return "badge badge-err";
  return "badge badge-unknown";
}

function renderStatusOverview() {
  const host = $("#extPanelsHost");
  if (!host) return;
  host.textContent = "";
  if (!catalog.length) {
    host.hidden = true;
    return;
  }
  host.hidden = false;
  host.style.display = "block";

  const card = document.createElement("div");
  card.className = "card rv seen";

  const head = document.createElement("div");
  head.className = "fc-overview-head";

  const h3 = document.createElement("h3");
  h3.textContent = "扩展功能中心";

  const btnAll = document.createElement("button");
  btnAll.type = "button";
  btnAll.className = "btn btn-primary btn-sm";
  btnAll.textContent = "进入功能中心 →";
  btnAll.addEventListener("click", () => {
    P()?.switchTab?.("features");
  });

  head.appendChild(h3);
  head.appendChild(btnAll);
  card.appendChild(head);

  const hint = document.createElement("p");
  hint.className = "hint";
  hint.textContent = "已按独立功能域收拢，点击任意扩展直达对应工作台（单扩展离线不影响状态页加载）。";
  card.appendChild(hint);

  const grid = document.createElement("div");
  grid.className = "fc-overview-grid";

  for (const ext of catalog) {
    const rt = runtimeMap.get(ext.id);
    const st = rt ? rt.status : "unknown";
    const info = RUNTIME_BADGE[st] || RUNTIME_BADGE.unknown;

    const tile = document.createElement("button");
    tile.type = "button";
    tile.className = "fc-overview-tile";

    const top = document.createElement("div");
    top.className = "fc-overview-top";
    top.appendChild(makeDot(st));

    const name = document.createElement("span");
    name.className = "fc-overview-name";
    name.textContent = String(ext.title || ext.id);
    top.appendChild(name);

    const badge = document.createElement("span");
    badge.className = badgeClassFor(st);
    badge.textContent = info.text;
    top.appendChild(badge);
    tile.appendChild(top);

    if (ext.subtitle) {
      const sub = document.createElement("span");
      sub.className = "fc-overview-sub";
      sub.textContent = String(ext.subtitle);
      tile.appendChild(sub);
    }

    tile.addEventListener("click", () => {
      activeExtId = ext.id;
      activeSurfaceMode = "auto";
      P()?.switchTab?.("features");
    });
    grid.appendChild(tile);
  }

  card.appendChild(grid);
  host.appendChild(card);
}

function renderFeatureMenu() {
  const bar = $("#fcMenuBar");
  if (!bar) return;
  bar.textContent = "";
  if (!catalog.length) {
    const p = document.createElement("p");
    p.className = "hint";
    p.style.margin = "0";
    p.textContent = "当前尚未加载外部或内置功能扩展。";
    bar.appendChild(p);
    return;
  }

  const tabsWrap = document.createElement("div");
  tabsWrap.className = "fc-tabs";

  for (const ext of catalog) {
    const rt = runtimeMap.get(ext.id);
    const st = rt ? rt.status : "unknown";
    const btn = document.createElement("button");
    btn.type = "button";
    btn.setAttribute("role", "tab");
    const isActive = ext.id === activeExtId;
    btn.setAttribute("aria-selected", isActive ? "true" : "false");
    btn.className = "fc-tab" + (isActive ? " active" : "");
    btn.appendChild(makeDot(st));

    const lbl = document.createElement("span");
    lbl.textContent = String(ext.title || ext.id);
    btn.appendChild(lbl);

    const cat = CATEGORY_LABELS[ext.category] || ext.category;
    if (cat) {
      const tag = document.createElement("span");
      tag.className = "fc-tab-cat";
      tag.textContent = cat;
      btn.appendChild(tag);
    }

    btn.addEventListener("click", () => {
      if (activeExtId === ext.id) return;
      activeExtId = ext.id;
      activeSurfaceMode = "auto";
      renderFeatureMenu();
      mountActiveExtension();
    });
    tabsWrap.appendChild(btn);
  }
  bar.appendChild(tabsWrap);

  const cur = catalog.find((e) => e.id === activeExtId);
  if (cur && cur.has_custom_panel && cur.has_declarative_card) {
    const effective = activeSurfaceMode === "auto" ? cur.preferred_surface : activeSurfaceMode;
    const sw = document.createElement("button");
    sw.type = "button";
    sw.className = "btn btn-sm fc-mode-switch";
    sw.textContent = effective === "custom" ? "切换轻量卡片视图" : "切换完整控制台视图";
    sw.addEventListener("click", () => {
      activeSurfaceMode = effective === "custom" ? "declarative" : "custom";
      renderFeatureMenu();
      mountActiveExtension();
    });
    bar.appendChild(sw);
  }
}

async function mountActiveExtension() {
  const stage = $("#fcStage");
  if (!stage || !P()) return;

  const mySeq = ++mountSeq;
  const myGen = authGen;
  runActiveCleanups();
  stage.textContent = "";

  const ext = catalog.find((e) => e.id === activeExtId) || catalog[0];
  if (!ext) {
    const empty = document.createElement("div");
    empty.className = "card rv seen";
    const p = document.createElement("p");
    p.className = "hint";
    p.textContent = "暂无可展示的功能模块。";
    empty.appendChild(p);
    stage.appendChild(empty);
    return;
  }
  activeExtId = ext.id;

  const surface =
    activeSurfaceMode === "declarative" && ext.has_declarative_card
      ? "declarative"
      : activeSurfaceMode === "custom" && ext.has_custom_panel
      ? "custom"
      : ext.preferred_surface;

  if (surface === "declarative" && ext.has_declarative_card) {
    activeDeclarativeHandle = mountDeclarativeCard({
      container: stage,
      extId: ext.id,
      title: ext.title,
      subtitle: ext.subtitle,
      panel: P(),
    });
    return;
  }

  if (surface === "custom" && ext.custom_panel) {
    const wrap = document.createElement("div");
    wrap.className = "card rv seen";
    wrap.dataset.extPanelId = ext.id;
    const loading = document.createElement("p");
    loading.className = "hint";
    loading.textContent = "正在隔离沙箱中加载扩展面板…";
    wrap.appendChild(loading);
    stage.appendChild(wrap);

    try {
      const ticketRes = await P().api(`/api/extensions/${encodeURIComponent(ext.id)}/panel-ticket`, { method: "POST" });
      if (mySeq !== mountSeq || myGen !== authGen) return;
      const frameUrl = String(ticketRes?.url || "");
      if (!frameUrl.startsWith(`/ext-panel/${encodeURIComponent(ext.id)}/`)) {
        throw new Error("扩展面板沙箱地址无效");
      }

      const iframe = document.createElement("iframe");
      iframe.className = "fc-ext-frame";
      iframe.setAttribute("sandbox", "allow-scripts");
      iframe.setAttribute("referrerpolicy", "no-referrer");
      iframe.title = `${ext.title} 扩展面板`;
      iframe.style.height = "260px";

      let inFlightCalls = 0;
      const MAX_CONCURRENT = 6;
      const MAX_BODY_BYTES = 1024 * 1024;

      const postToFrame = (payload) => {
        try {
          if (iframe.contentWindow) {
            iframe.contentWindow.postMessage(Object.assign({ __bhExt: 1 }, payload), "*");
          }
        } catch (_) {}
      };
      activeFramePost = postToFrame;

      const onMessage = async (event) => {
        if (event.source !== iframe.contentWindow) return;
        if (mySeq !== mountSeq || myGen !== authGen) return;
        const msg = event.data;
        if (!msg || msg.__bhExt !== 1) return;

        if (msg.method === "ext.ready") {
          postToFrame({ event: "theme", vars: collectThemeVars() });
          postToFrame({
            event: "state",
            tab: P().getCurrentTab() === "features" ? "status" : P().getCurrentTab(),
            active: P().getCurrentTab() === "features" && activeExtId === ext.id,
            authGen,
          });
          return;
        }
        if (msg.method === "ext.resize") {
          const h = Math.max(120, Math.min(2400, Math.ceil(Number(msg.height) || 260)));
          iframe.style.height = `${h}px`;
          return;
        }
        if (msg.method === "ext.toast") {
          P().toast(String(msg.message || ""), Boolean(msg.isError));
          return;
        }
        if (msg.method === "ext.openConsole") {
          window.BHExtHost?.openConsole?.(ext.id, String(msg.title || ext.title));
          return;
        }
        if (msg.method === "ext.confirm" && typeof msg.id === "number") {
          try {
            const ok = await P().uiConfirm(String(msg.message || ""), msg.opts || {});
            postToFrame({ id: msg.id, ok: true, data: Boolean(ok) });
          } catch (e) {
            postToFrame({ id: msg.id, ok: false, error: P().reasonOf(e) });
          }
          return;
        }
        if (msg.method === "ext.call" && typeof msg.id === "number") {
          const reqPath = String(msg.path || "");
          const httpMethod = String(msg.httpMethod || "GET").toUpperCase();
          if (!isAllowedExtPath(ext.id, reqPath)) {
            postToFrame({ id: msg.id, ok: false, status: 403, error: "已拦截越界扩展接口路径" });
            return;
          }
          if (!["GET", "POST", "PUT", "PATCH", "DELETE"].includes(httpMethod)) {
            postToFrame({ id: msg.id, ok: false, status: 405, error: "不支持的请求方法" });
            return;
          }
          if (msg.body !== undefined) {
            try {
              const serialized = JSON.stringify(msg.body);
              if (serialized && serialized.length > MAX_BODY_BYTES) {
                postToFrame({ id: msg.id, ok: false, status: 413, error: "请求体超过 1MiB 限制" });
                return;
              }
            } catch (_) {
              postToFrame({ id: msg.id, ok: false, status: 400, error: "请求体不可序列化" });
              return;
            }
          }
          if (inFlightCalls >= MAX_CONCURRENT) {
            postToFrame({ id: msg.id, ok: false, status: 429, error: "扩展并发请求数过多" });
            return;
          }
          inFlightCalls++;
          try {
            const opts = { method: httpMethod };
            if (msg.body !== undefined && httpMethod !== "GET") opts.body = msg.body;
            const res = await P().api(reqPath, opts);
            if (mySeq === mountSeq && myGen === authGen) {
              postToFrame({ id: msg.id, ok: true, data: res });
            }
          } catch (e) {
            if (mySeq === mountSeq && myGen === authGen) {
              postToFrame({ id: msg.id, ok: false, status: e?.status, error: P().reasonOf(e) });
            }
          } finally {
            inFlightCalls--;
          }
        }
      };

      window.addEventListener("message", onMessage);
      activeCleanups.push(() => {
        window.removeEventListener("message", onMessage);
        postToFrame({ event: "dispose" });
        iframe.src = "about:blank";
      });

      wrap.replaceChildren(iframe);
      iframe.src = frameUrl;
    } catch (e) {
      if (mySeq === mountSeq && myGen === authGen) {
        loading.className = "hint error-state";
        loading.textContent = "加载扩展面板失败：" + P().reasonOf(e);
        P().toast("加载扩展面板失败：" + P().reasonOf(e), true);
      }
    }
  }
}

async function loadRuntimeAsync() {
  if (!P()) return;
  const seq = ++runtimeSeq;
  const gen = authGen;
  try {
    const data = await P().api("/api/extensions/runtime");
    if (seq !== runtimeSeq || gen !== authGen) return;
    runtimeMap = new Map();
    for (const rt of Array.isArray(data?.runtimes) ? data.runtimes : []) {
      if (rt && rt.extension_id) runtimeMap.set(String(rt.extension_id), rt);
    }
    renderStatusOverview();
    if (P().getCurrentTab() === "features") {
      renderFeatureMenu();
    }
  } catch (_) {}
}

async function loadCatalog({ mountIfFeatures = false } = {}) {
  if (!P()) return;
  const seq = ++catalogSeq;
  const gen = authGen;
  try {
    const data = await P().api("/api/extensions/catalog");
    if (seq !== catalogSeq || gen !== authGen) return;
    catalog = Array.isArray(data?.extensions) ? data.extensions : [];
    if (!activeExtId || !catalog.some((e) => e.id === activeExtId)) {
      activeExtId = catalog[0]?.id || "";
    }
    renderStatusOverview();
    renderFeatureMenu();
    if (mountIfFeatures && P().getCurrentTab() === "features") {
      await mountActiveExtension();
    }
    // 异步拉取独立运行态，绝不阻塞目录首屏渲染
    loadRuntimeAsync();
  } catch (_) {
    if (seq !== catalogSeq || gen !== authGen) return;
    const host = $("#extPanelsHost");
    if (host) host.hidden = true;
  }
}

function wireFeatureCenter() {
  if (!P()) return;

  const syncBadge = $("#fcSyncBadge");
  const syncClient = createSyncClient({
    fetchStream: (path, init) => P().fetchRaw(path, init),
    onState(st) {
      if (!syncBadge) return;
      const map = {
        connected: "实时同步：已连接",
        reconnecting: "实时同步：重连中…",
        paused: "实时同步：后台暂停",
        offline: "实时同步：未连接",
      };
      syncBadge.textContent = map[st] || st;
    },
    onEvent(ev) {
      if (!ev || ev.type !== "resource.changed") return;
      const res = String(ev.resource || "");
      if (P().getCurrentTab() === "features" && activeExtId && res === `extension:${activeExtId}:state`) {
        if (activeDeclarativeHandle) {
          activeDeclarativeHandle.refresh();
        } else if (typeof activeFramePost === "function") {
          activeFramePost({ event: "resource.changed", detail: ev });
        }
      }
      document.dispatchEvent(new CustomEvent("bh:resourcechanged", { detail: ev }));
    },
  });

  $("#btnFcRefresh")?.addEventListener("click", () => {
    loadCatalog({ mountIfFeatures: true });
  });

  document.addEventListener("bh:authchanged", () => {
    authGen++;
    catalogSeq++;
    runtimeSeq++;
    mountSeq++;
    runActiveCleanups();
    catalog = [];
    runtimeMap = new Map();
    const stage = $("#fcStage");
    if (stage) stage.textContent = "";
    const host = $("#extPanelsHost");
    if (host) {
      host.textContent = "";
      host.hidden = true;
    }
    syncClient.restart();
    const tab = P().getCurrentTab();
    if (tab === "status" || tab === "features") {
      loadCatalog({ mountIfFeatures: tab === "features" });
    }
  });

  document.addEventListener("bh:tabactivate", (ev) => {
    const key = ev?.detail?.key;
    if (key === "features") {
      if (catalog.length) {
        renderFeatureMenu();
        mountActiveExtension();
        loadRuntimeAsync();
      } else {
        loadCatalog({ mountIfFeatures: true });
      }
    } else {
      // 离开功能中心立刻清理活跃扩展定时器，防后台空跑
      runActiveCleanups();
      const stage = $("#fcStage");
      if (stage) stage.textContent = "";
      if (key === "status") {
        loadCatalog({ mountIfFeatures: false });
      }
    }
  });

  syncClient.start();
  const initialTab = P().getCurrentTab();
  if (initialTab === "status" || initialTab === "features") {
    loadCatalog({ mountIfFeatures: initialTab === "features" });
  }
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", wireFeatureCenter);
} else {
  wireFeatureCenter();
}
