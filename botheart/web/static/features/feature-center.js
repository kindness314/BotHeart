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
  unavailable: { text: "离线", color: "var(--err, #d9534f)" },
  error: { text: "异常", color: "var(--err, #d9534f)" },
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

function runActiveCleanups() {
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
    // 兼容既有的自定义扩展脚本（如 MAA / AgentMeter）：在其处于功能中心当前页时映射 getCurrentTab() === "status"
    window.BotHeartExt = {
      api: (...a) => P().api(...a),
      esc: (v) => P().esc(v),
      toast: (m, isErr) => P().toast(m, isErr),
      uiConfirm: (m, opts) => P().uiConfirm(m, opts),
      reasonOf: (e) => P().reasonOf(e),
      getToken: () => P().getToken(),
      getCurrentTab: () => (P().getCurrentTab() === "features" ? "status" : P().getCurrentTab()),
      isActive: () => P().getCurrentTab() === "features" && activeExtId === ext.id,
      authGen: () => authGen,
      openConsole: (id, title) => window.BHExtHost?.openConsole?.(id, title),
      registerCleanup: (fn) => {
        if (typeof fn === "function") activeCleanups.push(fn);
      },
    };

    const wrap = document.createElement("div");
    wrap.className = "card rv seen";
    wrap.dataset.extPanelId = ext.id;
    wrap.innerHTML = String(ext.custom_panel.html || "");
    stage.appendChild(wrap);

    const scriptUrl = String(ext.custom_panel.script_url || "");
    if (scriptUrl) {
      try {
        const parsedScript = new URL(scriptUrl, window.location.origin);
        if (parsedScript.origin !== window.location.origin || !parsedScript.pathname.startsWith("/api/extensions/")) {
          throw new Error("已拦截非同源或越界扩展脚本地址");
        }
        const tok = P().getToken();
        const hdr = tok ? { Authorization: "Bearer " + tok } : {};
        const resp = await fetch(parsedScript.pathname + parsedScript.search, { headers: hdr, cache: "no-store" });
        if (!resp.ok || mySeq !== mountSeq || myGen !== authGen) return;
        const code = await resp.text();
        if (mySeq !== mountSeq || myGen !== authGen) return;
        const blobUrl = URL.createObjectURL(new Blob([code], { type: "text/javascript" }));
        let revoked = false;
        const revokeBlob = () => {
          if (revoked) return;
          revoked = true;
          URL.revokeObjectURL(blobUrl);
        };
        activeCleanups.push(revokeBlob);
        const s = document.createElement("script");
        s.src = blobUrl;
        s.onload = revokeBlob;
        s.onerror = revokeBlob;
        stage.appendChild(s);
      } catch (e) {
        if (mySeq === mountSeq && myGen === authGen) {
          P().toast("加载扩展脚本失败：" + P().reasonOf(e), true);
        }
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
    getToken: () => P().getToken(),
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
        } else {
          // 通知自定义面板立即触发一次轻量刷新（若存在约定刷新按钮）
          document.dispatchEvent(new CustomEvent("bh:resourcechanged", { detail: ev }));
        }
      }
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
