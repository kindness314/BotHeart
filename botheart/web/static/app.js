"use strict";

/* BotHeart 管理面板前端 —— 原生 JS + fetch，无构建、无外部 CDN */

document.documentElement.classList.add("js");

const TOKEN_KEY = "botheart_admin_token";
let token = localStorage.getItem(TOKEN_KEY) || "";

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

/* ---------------- 通用工具 ---------------- */

async function api(path, options = {}) {
  const headers = Object.assign({}, options.headers || {});
  if (token) headers["Authorization"] = "Bearer " + token;
  if (options.body !== undefined && !(options.body instanceof FormData)) {
    headers["Content-Type"] = "application/json";
    options = Object.assign({}, options, { body: JSON.stringify(options.body) });
  }
  const resp = await fetch(path, Object.assign({}, options, { headers }));
  if (resp.status === 401) {
    showLogin();
    const err = new Error("未授权，请先登录");
    err.unauthorized = true;
    throw err;
  }
  if (!resp.ok) {
    let detail = resp.status + " " + resp.statusText;
    try {
      const j = await resp.json();
      if (j && j.detail) {
        detail = typeof j.detail === "string" ? j.detail : JSON.stringify(j.detail);
      }
    } catch (e) { /* 忽略解析失败 */ }
    const err = new Error(detail);
    err.status = resp.status;
    throw err;
  }
  const text = await resp.text();
  return text ? JSON.parse(text) : null;
}

function toast(msg, isError = false) {
  const el = $("#toast");
  el.textContent = msg;
  el.classList.toggle("error", Boolean(isError));
  el.classList.remove("hidden");
  clearTimeout(toast._timer);
  toast._timer = setTimeout(() => el.classList.add("hidden"), 2600);
}

function fmtTime(ts) {
  if (!ts) return "-";
  return new Date(ts * 1000).toLocaleString("zh-CN", { hour12: false });
}

function esc(s) {
  return String(s == null ? "" : s)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

/* 四屏（运行状态 / 测试对话 / 会话 / 记忆库）统一状态语言：
   加载、空、失败、成功都写在屏内。失败只陈述“哪次读取没拿到 + 可重试”，
   不推断数据是否安全，也不靠颜色表达状态。 */
function reasonOf(e) {
  const raw = String((e && e.message) || "").trim();
  if (!raw) return "未知原因";
  if (/failed to fetch|networkerror|load failed|network request failed/i.test(raw)) return "网络不可用";
  return raw;
}

function readFailed(reason) {
  return "读取失败：" + reason + "。可稍后重试。";
}

function readErrorHtml(reason) {
  return "<p class='empty-state error-state' role='status'>" + esc(readFailed(reason)) + "</p>";
}

function setVal(id, v) {
  const el = $("#" + id);
  if (!el) return;
  if (el.type === "checkbox") el.checked = Boolean(v);
  else el.value = v == null ? "" : String(v);
}

function splitList(s) {
  return String(s || "").split(/[，,]/).map((x) => x.trim()).filter(Boolean);
}

/* ---------------- 开场 / 时钟 / 光环 / 报错条 / 数字滚动（demo 移植） ---------------- */

const REDUCE = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;

/* 运行时可变的动态偏好：用户在系统里切换后无需刷新 */
function reduceMotion() {
  return Boolean(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);
}

/* 开场计数（demo：800ms 计数 + 完成后 countUp + reveal） */
(function boot() {
  const bar = $("#bootbar"), num = $("#bootnum"), boot = $("#boot");
  if (!boot) return;
  if (REDUCE) {
    bar.style.width = "100%";
    num.textContent = "建立连接 100";
    boot.classList.add("gone");
    countUp();
    revealSeen($("#page-status"));
    return;
  }
  const t0 = performance.now(), DUR = 800;
  (function tick(t) {
    const p = Math.min(1, (t - t0) / DUR), v = Math.floor(p * 100);
    num.textContent = "建立连接 " + (v < 10 ? "00" : v < 100 ? "0" : "") + v;
    bar.style.width = v + "%";
    if (p < 1) requestAnimationFrame(tick);
    else setTimeout(() => { boot.classList.add("gone"); countUp(); revealSeen($("#page-status")); }, 160);
  })(performance.now());
})();

/* 光环刻度 + orb（#haloRing 内注入） */
(function halo() {
  const ring = $("#haloRing");
  if (!ring || ring.dataset.done) return;
  ring.dataset.done = "1";
  const ticks = document.createElement("div");
  ticks.className = "ticks";
  for (let i = 0; i < 36; i++) {
    const t = document.createElement("i");
    t.style.transform = "rotate(" + i * 10 + "deg)";
    if (i % 9 === 0) { t.style.height = "11px"; t.style.background = "rgba(255,255,255,.45)"; }
    ticks.appendChild(t);
  }
  ring.appendChild(ticks);
  const orb = document.createElement("div");
  orb.className = "orb";
  ring.appendChild(orb);
})();

/* 数字滚动 */
function countUp() {
  document.querySelectorAll("[data-count]").forEach((el) => {
    const target = +el.dataset.count, t0 = performance.now(), DUR = 700;
    (function tick(t) {
      const p = Math.min(1, (t - t0) / DUR), e = 1 - Math.pow(1 - p, 3);
      el.textContent = Math.floor(target * e).toLocaleString();
      if (p < 1) requestAnimationFrame(tick);
      else el.textContent = target.toLocaleString();
    })(performance.now());
  });
}

/* 顶部只展示真实运行指标；读取失败的单项显示 —，不沿用旧值或编造 100%。 */
let runtimeMetricsEpoch = 0;

function setMetric(id, text) {
  const el = $("#" + id);
  if (el) el.textContent = text;
}

function compactNumber(value) {
  const n = Math.max(0, Number(value) || 0);
  const unit = n >= 1000000 ? "M" : n >= 1000 ? "k" : "";
  if (!unit) return String(Math.round(n));
  const scaled = n / (unit === "M" ? 1000000 : 1000);
  return scaled.toFixed(1).replace(/\.0$/, "") + unit;
}

function successRate(usage, callsIncludeFailures) {
  const calls = Math.max(0, Number(usage && usage.calls) || 0);
  const errors = Math.max(0, Number(usage && usage.errors) || 0);
  const total = callsIncludeFailures ? calls : calls + errors;
  const succeeded = callsIncludeFailures ? calls - errors : calls;
  if (!total) return "—";
  const percent = succeeded / total * 100;
  return (Math.round(percent * 10) / 10).toString() + "%";
}

function setBasicHealth(ok) {
  const el = $("#metricBasic");
  if (!el) return;
  el.textContent = "基本功能 " + (ok ? "正常" : "错误");
  el.dataset.health = ok ? "good" : "bad";
}

function clearUsageMetrics() {
  setMetric("metricTokens", "Token —");
  setMetric("metricModelRate", "模型成功率 —");
  setMetric("metricSandboxRate", "沙盒成功率 —");
  setMetric("metricSandboxCalls", "沙盒调用 —");
}

function renderUsageMetrics(st) {
  const services = st.services || {};
  const buckets = Object.values((services.llm && services.llm.usage) || {});
  const total = buckets.reduce((acc, bucket) => {
    acc.tokens += Math.max(0, Number(bucket.prompt) || 0) + Math.max(0, Number(bucket.completion) || 0);
    acc.calls += Math.max(0, Number(bucket.calls) || 0);
    acc.errors += Math.max(0, Number(bucket.errors) || 0);
    return acc;
  }, { tokens: 0, calls: 0, errors: 0 });
  setMetric("metricTokens", "Token " + compactNumber(total.tokens));
  setMetric("metricModelRate", "模型成功率 " + successRate(total));
  const sandbox = (services.sandbox && services.sandbox.usage) || {};
  setMetric("metricSandboxRate", "沙盒成功率 " + successRate(sandbox, true));
  setMetric("metricSandboxCalls", "沙盒调用 " + (Number(sandbox.calls) || 0));
}

async function loadRuntimeAuxMetrics(epoch) {
  const [pluginsResult, logsResult] = await Promise.allSettled([
    api("/api/plugins"), api("/api/logs?lines=200"),
  ]);
  if (epoch !== runtimeMetricsEpoch) return;
  if (pluginsResult.status === "fulfilled" && Array.isArray(pluginsResult.value)) {
    const enabled = pluginsResult.value.filter((plugin) => Boolean(plugin.enabled)).length;
    setMetric("metricPlugins", "插件 " + enabled + " 开启");
  } else {
    setMetric("metricPlugins", "插件 —");
  }
  if (logsResult.status === "fulfilled") {
    const lines = String((logsResult.value && logsResult.value.lines) || "").split("\n");
    const errors = lines.filter((line) => /\bERROR\b/i.test(line)).length;
    setMetric("metricErrors", "最近报错 " + errors);
  } else {
    setMetric("metricErrors", "最近报错 —");
  }
}

/* 时钟（rAF：跳秒 tick + 进度条 + 日期） */
(function clock() {
  const h = $("#c-h"), m = $("#c-m"), s = $("#c-s"), bar = $("#cbar"), date = $("#cdate"), tEl = $("#clock");
  if (!h || !m || !s || !bar || !date) return;
  let lastS = -1;
  const z = (n) => (n < 10 ? "0" : "") + n;
  (function tick() {
    const d = new Date();
    h.textContent = z(d.getHours());
    m.textContent = z(d.getMinutes());
    s.textContent = z(d.getSeconds());
    bar.style.width = ((d.getSeconds() + d.getMilliseconds() / 1000) / 60) * 100 + "%";
    date.textContent = d.getFullYear() + "-" + z(d.getMonth() + 1) + "-" + z(d.getDate()) + " " + "日一二三四五六"[d.getDay()];
    if (d.getSeconds() !== lastS) {
      lastS = d.getSeconds();
      if (tEl) { tEl.classList.add("tick"); setTimeout(() => tEl.classList.remove("tick"), 90); }
    }
    requestAnimationFrame(tick);
  })();
})();

/* 背景叙事画布见 story.js：只由 /api/status 与真实会话/记忆事实驱动 */

/* ---------------- 交互动效（reduced-motion 下全部不启用） ---------------- */

if (!REDUCE) {
  /* 底图视差 */
  (function () {
    const bg = document.getElementById("bg");
    if (!bg) return;
    let raf = null, mx = 0, my = 0;
    document.addEventListener("mousemove", (e) => {
      mx = e.clientX;
      my = e.clientY;
      if (raf) return;
      raf = requestAnimationFrame(() => {
        const x = mx / innerWidth - .5, y = my / innerHeight - .5;
        bg.style.transform = "translate(" + (-x * 8).toFixed(1) + "px," + (-y * 6).toFixed(1) + "px)";
        raf = null;
      });
    });
  })();

  /* 卡片倾斜（只做位移）+ node 环加速——事件委托：动态卡片（statusGrid 每次重建）同样生效 */
  let tiltPending = null;
  document.addEventListener("pointermove", (e) => {
    tiltPending = e;
    if (tiltRaf) return;
    tiltRaf = requestAnimationFrame(() => {
      tiltRaf = 0;
      const ev = tiltPending;
      if (!ev) return;
      const card = ev.target.closest && ev.target.closest(".card");
      if (card) {
        const r = card.getBoundingClientRect();
        const px = (ev.clientX - r.left) / r.width, py = (ev.clientY - r.top) / r.height;
        card.style.transform = "perspective(700px) rotateX(" + ((.5 - py) * 5).toFixed(2) + "deg) rotateY(" + ((px - .5) * 6).toFixed(2) + "deg)";
        const ring = card.querySelector(".node .ring");
        if (ring) ring.style.animationDuration = .9 + Math.abs(px - .5) * 2.4 + "s";
      }
    });
  });
  let tiltRaf = 0;
  document.addEventListener("pointerover", (e) => {
    const card = e.target.closest && e.target.closest(".card");
    if (!card || card === document._tiltCard) return;
    if (document._tiltCard) {
      document._tiltCard.style.transform = "";
      const pr = document._tiltCard.querySelector(".node .ring");
      if (pr) pr.style.animationDuration = "";
    }
    document._tiltCard = card;
  });
  document.addEventListener("pointerleave", (e) => {
    const card = document._tiltCard;
    if (!card) return;
    card.style.transform = "";
    const ring = card.querySelector(".node .ring");
    if (ring) ring.style.animationDuration = "";
    document._tiltCard = null;
  }, true);

  /* 导航磁吸（最大 2px） */
  $$("#tabbar .tab").forEach((b) => {
    b.addEventListener("pointermove", (e) => {
      const r = b.getBoundingClientRect();
      const dx = Math.max(-2, Math.min(2, (e.clientX - (r.left + r.width / 2)) * .06));
      const dy = Math.max(-2, Math.min(2, (e.clientY - (r.top + r.height / 2)) * .08));
      b.style.transform = "translate(" + dx.toFixed(1) + "px," + dy.toFixed(1) + "px)";
    });
    b.addEventListener("pointerleave", () => { b.style.transform = ""; });
  });
}

/* 标题逐字（含 reduced-motion 也拆分但无动画延迟） */
(function titleSplit() {
  const h = document.querySelector(".bn-title");
  if (!h || h.dataset.split) return;
  h.dataset.split = "1";
  const text = h.textContent, frag = document.createDocumentFragment();
  text.split("").forEach((ch, i) => {
    const sp = document.createElement("span");
    sp.className = "L";
    sp.textContent = ch;
    if (!REDUCE) {
      sp.style.animationDelay = i * 45 + "ms";
      sp.addEventListener("animationend", function () { this.style.animation = "none"; });
    }
    frag.appendChild(sp);
  });
  h.textContent = "";
  h.appendChild(frag);
})();

/* ---------------- 页面清单与统一导航（双裁切控制器） ---------------- */

const TAB_ORDER = ["status", "chat", "history", "tasks", "logs", "memories", "persons", "persona", "settings", "qq", "qqadmin", "plugins", "approvals"];
/* 顶栏 4 组页签 ↔ 13 屏的映射（组内子页由 subbar 切换） */
const GROUP_PAGES = [
  ["status"],
  ["chat", "history", "tasks", "logs"],
  ["memories", "persons", "persona"],
  ["settings", "qq", "qqadmin", "plugins", "approvals"],
];
const PAGE_LABELS = { status: "运行状态", settings: "设置", persona: "人设", memories: "记忆库", persons: "人物", plugins: "插件", approvals: "审批", qq: "QQ 接入", qqadmin: "QQ 管理", chat: "测试对话", history: "会话", tasks: "任务", logs: "日志" };
/* ---------------- 叙事事实：只由真实 API / 数据库结果写入 ---------------- */

const storyFacts = { machineReady: false, humanPresent: false, memoryCount: 0, sessionCount: 0, personCount: 0, activeDays: 0, preferenceCount: 0, correctionCount: 0 };

function syncStory() {
  storyFacts.humanPresent = storyFacts.sessionCount > 0 || storyFacts.personCount > 0;
  if (!window.BHStory) return;
  window.BHStory.update({
    machineReady: storyFacts.machineReady,
    humanPresent: storyFacts.humanPresent,
    memoryCount: storyFacts.memoryCount,
    sessionCount: storyFacts.sessionCount,
    activeDays: storyFacts.activeDays,
    preferenceCount: storyFacts.preferenceCount,
    correctionCount: storyFacts.correctionCount,
  });
}

async function loadStoryFacts() {
  const r = await api("/api/story");
  for (const key of ["memoryCount", "sessionCount", "personCount", "activeDays", "preferenceCount", "correctionCount"]) {
    const value = Number(r[key]);
    if (Number.isFinite(value) && value >= 0) storyFacts[key] = Math.floor(value);
  }
  syncStory();
}

let currentTab = "status";
let logTimer = null;
let activeIdx = 0;

const viewport = $("#viewport"), nav = $("#tabbar"),
  dots = $("#dots"), idxEl = $("#idx"), prevBtn = $("#prev"), nextBtn = $("#next");

function revealSeen(panel) {
  if (!panel) return;
  panel.querySelectorAll(".rv").forEach((el, k) => {
    if (el.classList.contains("seen")) return;
    setTimeout(() => el.classList.add("seen"), 36 * Math.min(k, 12));
  });
}

function groupOf(idx) {
  for (let g = 0; g < GROUP_PAGES.length; g++) {
    if (GROUP_PAGES[g].includes(TAB_ORDER[idx])) return g;
  }
  return 0;
}

/* 组内子页条：渲染当前组子页，点击直接 goTo */
/* 竖列常用功能：动作按钮（data-act）→ 全局 ACT 动作表 */
const QUICK_ACTIONS = [
  { act: "refresh-status", label: "刷新状态" },
  { act: "export", label: "导出备份" },
  { act: "refresh-approvals", label: "刷新审批" },
];
function renderSubbar(idx) {
  const bar = $("#subbar");
  if (!bar) return;
  const g = groupOf(idx);
  const pages = GROUP_PAGES[g];
  bar.classList.remove("hidden");
  const grpLabel = document.querySelector("#tabbar .tab[data-group='" + g + "'] .zh")?.textContent || "";
  bar.innerHTML =
    "<button type='button' class='drawer-tab' aria-label='展开导航' aria-controls='subbar' aria-expanded='false'><span class='rack'><i></i></span></button>" +
    (pages.length < 2 ? "" :
    "<div class='subgrp'><div class='inner'>" +
    "<span class='grp-label'>" + grpLabel + "</span>" +
    pages.map((k) =>
      "<button type='button' class='sub" + (k === TAB_ORDER[idx] ? " on" : "") + "' data-page='" + k + "'>" + (PAGE_LABELS[k] || k) + "</button>"
    ).join("") +
    "</div></div>") +
    "<div class='subgrp'><div class='inner'>" +
    "<span class='grp-label'>常用功能</span>" +
    QUICK_ACTIONS.map((q) =>
      "<button type='button' class='sub' data-act='" + q.act + "'>" + q.label + "</button>"
    ).join("") +
    "</div></div>";
  syncDrawer();
}
const QUICK_ACTS = {
  "refresh-status": () => loadStatus(),
  "export": () => $("#btnExport").click(),
  "refresh-approvals": () => loadApprovals().catch((e) => toast(e.message, true)),
};

/* 抽屉：宽屏默认展开。鼠标移入自动打开；关闭只由点击/Escape 触发，不按右滑或移出切换。 */
let drawerPinned = window.innerWidth >= 1100;
let drawerOpenState = null;
let drawerHoverSuppressed = false;
function drawerParts() {
  const bar = $("#subbar");
  const tab = bar ? bar.querySelector(".drawer-tab") : null;
  return { bar, tab };
}
function syncDrawer() {
  const { bar, tab } = drawerParts();
  if (!bar) return;
  const open = drawerPinned;
  if (open !== drawerOpenState) {
    bar.classList.toggle("open", open);
    drawerOpenState = open;
  }
  if (!tab) return;
  tab.setAttribute("aria-expanded", open ? "true" : "false");
  tab.setAttribute("aria-label", open ? "收起导航" : "鼠标移入展开导航");
}
function closeDrawer(returnFocus) {
  drawerHoverSuppressed = true;
  drawerPinned = false;
  syncDrawer();
  const { tab } = drawerParts();
  if (returnFocus && tab) tab.focus({ preventScroll: true });
}

document.addEventListener("pointerover", (e) => {
  const inside = Boolean(e.target.closest && e.target.closest("#subbar"));
  if (!inside) {
    drawerHoverSuppressed = false; // 指针已进入其他区域，下一次移入侧栏可重新展开
    return;
  }
  if (drawerHoverSuppressed) return;
  drawerPinned = true;
  syncDrawer();
});

$("#subbar").addEventListener("click", (e) => {
  const tab = e.target.closest(".drawer-tab");
  if (tab) {
    const { bar } = drawerParts();
    if (bar && bar.classList.contains("open")) {
      closeDrawer(false); // 点击关闭后，鼠标离开前不因悬停立即重开
    } else if (e.detail === 0) {
      drawerHoverSuppressed = false;
      drawerPinned = true; // 键盘触发 click（Enter/Space）仍可打开
    }
    syncDrawer();
    tab.focus({ preventScroll: true });
    return;
  }
  const actBtn = e.target.closest(".sub[data-act]");
  if (actBtn) { QUICK_ACTS[actBtn.dataset.act]?.(); return; }
  const pageBtn = e.target.closest(".sub[data-page]");
  if (pageBtn) closeDrawer(false); /* 切页由 BHNav 统一接管 */
});
document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape") return;
  const { bar } = drawerParts();
  if (!bar || !bar.classList.contains("open")) return;
  const modal = document.querySelector(".modal-backdrop:not(.hidden)");
  if (modal) return; /* 弹窗优先消费 Escape */
  e.preventDefault();
  closeDrawer(true);
});

const TAB_LOADERS = {
  status: loadStatus,
  settings: loadSettings,
  persona: loadPersona,
  memories: loadMemories,
  persons: loadPersons,
  plugins: loadPlugins,
  approvals: loadApprovals,
  chat: async () => {},
  history: loadHistory,
  tasks: loadTasks,
  qq: loadQQ,
  qqadmin: loadQqAdmin,
  logs: loadLogs,
};

/* 页面元素清单：DOM 顺序由控制器按 TAB_ORDER 重排，业务只声明 key 与分组 */
const NAV_PAGES = TAB_ORDER.map((key, i) => ({
  key,
  element: document.getElementById("page-" + key),
  group: groupOf(i),
  label: PAGE_LABELS[key] || key,
})).filter((page) => page.element);

const bhNav = window.BHNav.create({
  viewport,
  stage: document.getElementById("pageStage"),
  pages: NAV_PAGES,
  elements: {
    tabbar: nav,
    subbar: $("#subbar"),
    dots,
    prev: prevBtn,
    next: nextBtn,
    idx: idxEl,
  },
  onActivate(key, index, source) {
    currentTab = key;
    activeIdx = index;
    renderSubbar(index);
    if (window.BHStory) window.BHStory.update({ scene: ["status", "session", "memory", "config"][groupOf(index)], page: TAB_ORDER[index] });
    revealSeen(document.getElementById("page-" + key));
    if (key === "logs") refreshLogTimer();
    else clearInterval(logTimer);
    const loader = TAB_LOADERS[key];
    if (loader) loader().catch((e) => toast("加载失败：" + e.message, true));
  },
});

/* 首屏叙事事实：状态屏已由首次 onActivate 加载；这里补齐真实会话数与人物数。
   两个请求各自失败各自收敛（会话读失败已在屏内交代），绝不把未知当成 0 以外的猜测。 */
async function primeStoryFacts() {
  /* 两个事实各自收敛：会话列表读/渲染失败不得让人物事实与 syncStory 一起丢 */
  try {
    await loadHistory();
  } catch (e) {
    console.warn("[BHStory] 首屏会话事实加载失败", e);
  }
  try {
    await loadPersons();
  } catch (e) {
    console.warn("[BHStory] 首屏人物事实加载失败", e);
  }
  syncStory();
  try {
    await loadStoryFacts();
  } catch (e) {
    console.warn("[BHStory] 六层聚合事实加载失败", e);
  }
}
primeStoryFacts();

/* 页面落定（转场结束 / 减少动态直接交换）后，聊天屏把焦点送到输入框 */
document.addEventListener("bh:pageshown", (event) => {
  const key = event.detail && event.detail.key;
  if (key !== "chat") return;
  const panel = document.getElementById("page-chat");
  const chatText = $("#chatText");
  if (chatText && panel && panel.scrollTop <= 1) chatText.focus({ preventScroll: true });
});

/* 目标落定后只重载真实数据；背景叙事由 story.js 按真实状态绘制 */
function switchTab(name) {
  const i = TAB_ORDER.indexOf(name);
  if (i < 0) return;
  if (i === activeIdx) {
    const loader = TAB_LOADERS[name];
    if (loader) loader().catch((e) => toast("加载失败：" + e.message, true));
    return;
  }
  bhNav.goTo(i, "program");
}

/* ---------------- 状态页 ---------------- */

async function loadStatus() {
  let st;
  const metricsEpoch = ++runtimeMetricsEpoch;
  loadRuntimeAuxMetrics(metricsEpoch);
  try {
    st = await api("/api/status");
  } catch (e) {
    /* 状态读不到时只陈述失败：不改 storyFacts，不猜测机器是否就绪 */
    const reason = reasonOf(e);
    const stateEl = $("#shState");
    if (stateEl) stateEl.textContent = "读取失败";
    const dot = document.querySelector(".sh-state .dot");
    if (dot) {
      dot.classList.remove("ok");
      dot.classList.add("bad");
    }
    const lineEl = $("#shLine");
    if (lineEl) lineEl.textContent = readFailed(reason);
    /* 顶部只报基本功能错误；未知用量清空，详细失败原因留在本屏。 */
    setBasicHealth(false);
    clearUsageMetrics();
    const subEl = $("#shSub");
    if (subEl) subEl.textContent = "";
    /* 上一次的数字不属于这次读取：清空而不是继续展示成“当前状态” */
    for (const id of ["#shKpis", "#statusUsage"]) {
      const el = $(id);
      if (el) el.innerHTML = "";
    }
    const grid = $("#statusGrid");
    if (grid) grid.innerHTML = readErrorHtml(reason);
    const extra = $("#statusExtra");
    if (extra) extra.innerHTML = '<h3>概览</h3><p class="hint">本次读取失败，概览暂不可用。</p>';
    /* 连状态接口都拿不到 → 页头徽标同步说明；HTTP 4xx/5xx 说明服务还在，只在屏内说 */
    if (reason === "网络不可用") {
      const badge = $("#connStatus");
      if (badge) {
        badge.textContent = "连接失败：" + reason;
        badge.classList.add("error");
      }
    }
    return;
  }
  const s = st.services || {};
  const badge = $("#connStatus");
  if (badge) {
    badge.textContent = "已连接";
    badge.classList.remove("error");
  }
  const cards = [
    {
      name: "大模型",
      ok: !(s.llm && s.llm.mock),
      stat: (s.llm && s.llm.model) || "-",
      foot: (s.llm && s.llm.mock ? "演示模式（mock）" : "真实调用") + " · " + ((s.llm && s.llm.base_url) || "-"),
    },
    {
      name: "QQ 接入",
      ok: Boolean(s.napcat && s.napcat.connected),
      stat: s.napcat && s.napcat.connected ? "在线" : "离线",
      foot: "NapCat · " + ((s.napcat && s.napcat.ws_url) || "-"),
    },
    {
      name: "向量记忆",
      ok: Boolean(s.qdrant && s.qdrant.available),
      stat: s.qdrant && s.qdrant.available ? "可用" : "降级",
      foot: s.qdrant && s.qdrant.available ? "Qdrant 已连接" : "纯 SQLite 兜底",
    },
    {
      name: "代码沙箱",
      ok: Boolean(s.sandbox && s.sandbox.available),
      stat: s.sandbox && s.sandbox.enabled ? (s.sandbox.available ? "就绪" : "不可用") : "关闭",
      foot: "开关 " + (s.sandbox && s.sandbox.enabled ? "ON" : "OFF") + " · 隔离执行",
    },
  ];
  const grid = $("#statusGrid");
  grid.innerHTML = "";
  cards.forEach((c, i) => {
    const card = document.createElement("div");
    card.className = "card rv";
    card.innerHTML =
      "<div class='body'>" +
      "<div class='code'>S.0" + (i + 1) + "</div>" +
      "<div class='top'>" +
      "<span class='node' aria-hidden='true'><svg viewBox='0 0 22 22'><circle class='ring' cx='11' cy='11' r='9'/><circle class='core' cx='11' cy='11' r='3.2'/></svg></span>" +
      "<span class='state " + (c.ok ? "ok" : "bad") + "'>" + (c.ok ? "● 正常" : "○ 异常") + "</span>" +
      "</div>" +
      "<div class='name'>" + esc(c.name) + "</div>" +
      "<div class='stat'>" + esc(c.stat) + "</div>" +
      "<div class='foot'>" + esc(c.foot) + "</div>" +
      "</div>";
    grid.appendChild(card);
  });
  const d = st.data || {};
  storyFacts.machineReady = true;
  const memories = Number(d.memories);
  if (d.memories !== undefined && d.memories !== null && Number.isFinite(memories)) {
    storyFacts.memoryCount = Math.max(0, Math.floor(memories));
  }
  syncStory();
  const okCount = cards.filter((c) => c.ok).length;
  const allOk = okCount === cards.length;
  setBasicHealth(allOk);
  renderUsageMetrics(st);
  $("#shState").textContent = allOk ? "全部正常" : okCount + "/" + cards.length + " 服务正常";
  const dot = document.querySelector(".sh-state .dot");
  if (dot) {
    dot.classList.remove("ok", "bad");
    dot.classList.add(allOk ? "ok" : "bad");
  }
  $("#shLine").textContent = allOk ? "所有服务正常。" : cards.filter((c) => !c.ok).map((c) => c.name).join("、") + " 异常。";
  $("#shSub").textContent = "最近同步 " + new Date().toLocaleTimeString("zh-CN", { hour12: false });
  const kpis = [
    [d.memories !== undefined ? d.memories : 0, "记忆条目"],
    [d.archived_messages !== undefined ? d.archived_messages : 0, "已归档消息"],
    [st.version || "-", "版本"],
    [d.db_size_mb !== undefined ? d.db_size_mb : 0, "库体 MB"],
  ];
  $("#shKpis").innerHTML = kpis
    .map(([v, label]) => "<div class='kpi'><b" + (typeof v === "number" ? " data-count='" + v + "'>0" : ">" + esc(v)) + "</b><span>" + label + "</span></div>")
    .join("");
  $("#statusUsage").innerHTML = [
    [d.memories || 0, "记忆条目"],
    [d.archived_messages || 0, "已归档消息"],
    [d.db_size_mb !== undefined ? d.db_size_mb : 0, "库体 MB"],
  ]
    .map(([v, label]) => "<div class='u rv'><b data-count='" + v + "'>0</b><span>" + label + "</span></div>")
    .join("");
  $("#statusExtra").innerHTML =
    "<h3>概览</h3><p>版本 <code>" + esc(st.version || "-") +
    "</code> ｜ 当前人设：" + esc(st.persona_name || "（未设置）") + "</p>" +
    (d.db_size_mb !== undefined
      ? "<p>数据库 <code>" + esc(String(d.db_size_mb)) + " MB</code> ｜ 记忆 <code>" + esc(String(d.memories || 0)) + "</code> 条 ｜ 已归档消息 <code>" + esc(String(d.archived_messages || 0)) + "</code> 条</p>"
      : "");
  $("#resPersona").textContent = st.persona_name || "-";
  $("#resMemories").textContent = d.memories !== undefined ? d.memories : "-";
  countUp();
  revealSeen($("#page-status"));

}
$("#btnRefreshStatus").addEventListener("click", () => {
  loadStatus();
});

/* 导出数据备份：带鉴权下载 JSON */
$("#btnExport").addEventListener("click", async () => {
  try {
    const r = await fetch("/api/export", { headers: token ? { Authorization: "Bearer " + token } : {} });
    if (!r.ok) throw new Error("导出失败（HTTP " + r.status + "）");
    const blob = await r.blob();
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = "botheart-backup-" + new Date().toISOString().slice(0, 10) + ".json";
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(a.href);
    toast("已导出数据备份");
  } catch (e) {
    toast(e.message, true);
  }
});

/* ---------------- 设置页 ---------------- */

const SET_FIELD_IDS = {
  llm_base_url: "setLlmBaseUrl",
  llm_api_key: "setLlmApiKey",
  llm_chat_model: "setLlmChatModel",
  llm_think_model: "setLlmThinkModel",
  llm_embed_model: "setLlmEmbedModel",
  llm_mock: "setLlmMock",
  llm_block_pro: "setLlmBlockPro",
  asr_enabled: "setAsrEnabled",
  asr_base_url: "setAsrBaseUrl",
  asr_api_key: "setAsrApiKey",
  asr_model: "setAsrModel",
  vision_model: "setVisionModel",
  vision_base_url: "setVisionBaseUrl",
  vision_api_key: "setVisionApiKey",
  search_provider: "setSearchProvider",
  search_api_key: "setSearchApiKey",
  napcat_ws_url: "setNapcatWsUrl",
  napcat_token: "setNapcatToken",
  napcat_qq: "setNapcatQq",
  initiator_enabled: "setInitiatorEnabled",
  initiator_interval_min: "setInitiatorInterval",
  initiator_max_per_day: "setInitiatorMaxPerDay",
  initiator_wake_hour: "setWakeHour",
  initiator_sleep_hour: "setSleepHour",
  // 开放范围
  private_policy: "setPrivatePolicy",
  owner_binding: "setOwnerBinding",
  group_allow: "setGroupAllow",
  group_block: "setGroupBlock",
  // 对话行为
  agent_tool_rounds: "setAgentToolRounds",
  history_turns: "setHistoryTurns",
  rate_window_s: "setRateWindow",
  // 记忆系统
  memory_recall_k: "setMemRecallK",
  memory_core_max: "setMemCoreMax",
  memory_consolidate_interval_min: "setMemConsolidateMin",
  memory_recency_halflife_days: "setMemHalfLife",
  memory_delete_importance: "setMemDelImportance",
  memory_delete_age_days: "setMemDelAge",
  memory_content_max_chars: "setMemContentMax",
  // 沙箱
  sandbox_timeout: "setSandboxTimeout",
  sandbox_retry_attempts: "setSandboxRetry",
  // 人格成长
  growth_enabled: "setGrowthEnabled",
  // 主动对话
  initiator_channel_cooldown_s: "setInitiatorCooldown",
};

let settingsSnapshot = null;

/* 常见 LLM 供应商预设（OpenAI 兼容接口）。模型名为推荐值，可手动修改。 */
const LLM_PROVIDERS = [
  { id: "openai", label: "OpenAI", base_url: "https://api.openai.com/v1", models: ["gpt-4o-mini", "gpt-4o", "gpt-4.1-mini", "gpt-4.1"], embed: "text-embedding-3-small" },
  { id: "deepseek", label: "DeepSeek", base_url: "https://api.deepseek.com/v1", models: ["deepseek-chat", "deepseek-reasoner"], embed: "" },
  { id: "qwen", label: "通义千问（阿里云）", base_url: "https://dashscope.aliyuncs.com/compatible-mode/v1", models: ["qwen-plus", "qwen-max", "qwen-turbo"], embed: "text-embedding-v3" },
  { id: "kimi", label: "Kimi（月之暗面）", base_url: "https://api.moonshot.cn/v1", models: ["kimi-k2-0905-preview", "moonshot-v1-32k"], embed: "" },
  { id: "glm", label: "智谱 GLM", base_url: "https://open.bigmodel.cn/api/paas/v4", models: ["glm-4-flash", "glm-4-plus", "glm-4-air"], embed: "embedding-3" },
  { id: "siliconflow", label: "硅基流动", base_url: "https://api.siliconflow.cn/v1", models: ["deepseek-ai/DeepSeek-V3", "Qwen/Qwen2.5-72B-Instruct", "deepseek-ai/DeepSeek-R1"], embed: "BAAI/bge-m3" },
  { id: "ollama", label: "Ollama（本地）", base_url: "http://localhost:11434/v1", models: ["qwen2.5", "llama3.1", "deepseek-r1"], embed: "nomic-embed-text" },
  { id: "gemini", label: "Google Gemini", base_url: "https://generativelanguage.googleapis.com/v1beta/openai/", models: ["gemini-2.0-flash", "gemini-2.5-pro", "gemini-2.5-flash"], embed: "text-embedding-004" },
  { id: "opencode-go", label: "OpenCode Go（订阅套餐）", base_url: "https://opencode.ai/zen/go/v1", models: ["deepseek-v4-flash", "deepseek-v4-pro", "glm-5.2", "kimi-k3", "kimi-k2.7-code", "qwen3.7-plus", "minimax-m3", "grok-4.5"], embed: "" },
  { id: "opencode", label: "OpenCode Zen（按量付费）", base_url: "https://opencode.ai/zen/v1", models: ["deepseek-v4-flash", "deepseek-v4-pro", "deepseek-v4-flash-free", "glm-5.2", "kimi-k2.7-code"], embed: "" },
  { id: "groq", label: "Groq（快）", base_url: "https://api.groq.com/openai/v1", models: ["llama-3.3-70b-versatile", "llama-3.1-8b-instant", "gemma2-9b-it"], embed: "" },
  { id: "mistral", label: "Mistral AI", base_url: "https://api.mistral.ai/v1", models: ["mistral-large-latest", "mistral-small-latest", "codestral-latest"], embed: "mistral-embed" },
  { id: "xai", label: "xAI（Grok）", base_url: "https://api.x.ai/v1", models: ["grok-2-latest", "grok-beta"], embed: "" },
  { id: "openrouter", label: "OpenRouter（聚合）", base_url: "https://openrouter.ai/api/v1", models: ["deepseek/deepseek-chat", "openai/gpt-4o", "anthropic/claude-3.5-sonnet"], embed: "" },
  { id: "together", label: "Together AI", base_url: "https://api.together.xyz/v1", models: ["meta-llama/Llama-3.3-70B-Instruct-Turbo", "deepseek-ai/DeepSeek-V3"], embed: "" },
];
/* 注：Anthropic Claude 官方不提供 OpenAI 兼容端点，需第三方代理，未列入预设；
   OpenCode Go（订阅）与 Zen（按量）是不同计费通道：
   - Go：https://opencode.ai/zen/go/v1 —— 用订阅额度（$10/月，每 5 小时限额）
   - Zen：https://opencode.ai/zen/v1 —— 用充值 credits
   两者共用一个 API key，但端点不同，走错会报 Insufficient balance。
   模型列表可查 https://opencode.ai/zen/go/v1/models；
   opencode serve（本地服务器）为自定义接口，不能作为 LLM 供应商。 */

/* 实时拉取的模型列表（与预设合并去重后填充 datalist） */
let fetchedModels = [];

function renderModelList() {
  const dl = $("#modelList");
  dl.innerHTML = "";
  const blockPro = $("#setLlmBlockPro")?.checked !== false; // 默认禁 pro
  const isPro = (m) => m && m.toLowerCase().split(/[-._/: ]/).includes("pro");
  const seen = new Set();
  const add = (m) => {
    if (!m || seen.has(m)) return;
    if (blockPro && isPro(m)) return;
    seen.add(m);
    const op = document.createElement("option");
    op.value = m;
    dl.appendChild(op);
  };
  fetchedModels.forEach(add); // 实时拉取的排前面
  LLM_PROVIDERS.forEach((p) => p.models.forEach(add));
}

async function refreshModelList(silent = false) {
  const hint = $("#modelListHint");
  const baseUrl = $("#setLlmBaseUrl").value.trim();
  const apiKey = $("#setLlmApiKey").value.trim();
  if (!baseUrl) {
    if (!silent) hint.textContent = "先填写接口地址。";
    return;
  }
  if (!apiKey || apiKey.includes("*")) {
    // key 未填或仍是打码占位：用已保存的 key（后端回退）
  }
  if (!silent) hint.textContent = "正在拉取模型列表…";
  try {
    const qs = new URLSearchParams({ base_url: baseUrl });
    // 明文 key 走 header（进 URL 会落 uvicorn/代理访问日志）
    const opts = apiKey && !apiKey.includes("*") ? { headers: { "X-Api-Key": apiKey } } : {};
    const r = await api("/api/settings/llm_models?" + qs.toString(), opts);
    if (r.ok) {
      fetchedModels = r.models || [];
      renderModelList();
      hint.textContent = `已拉取 ${fetchedModels.length} 个模型（输入时可下拉选择）。`;
    } else {
      hint.textContent = "拉取失败：" + (r.message || "未知错误");
    }
  } catch (e) {
    if (!silent) hint.textContent = "拉取失败：" + e.message;
  }
}

$("#btnRefreshModels").addEventListener("click", () => refreshModelList());
$("#setLlmBlockPro").addEventListener("change", renderModelList);

function fillProviderSelect() {
  const sel = $("#setLlmProvider");
  LLM_PROVIDERS.forEach((p) => {
    const opt = document.createElement("option");
    opt.value = p.id;
    opt.textContent = p.label;
    sel.appendChild(opt);
  });
  renderModelList();
}

function applyProvider(id) {
  const p = LLM_PROVIDERS.find((x) => x.id === id);
  if (!p) return;
  setVal("setLlmBaseUrl", p.base_url);
  const blockPro = $("#setLlmBlockPro")?.checked !== false; // 默认禁 pro
  const isPro = (m) => m && m.toLowerCase().split(/[-._/: ]/).includes("pro");
  const pick = (skipFirst) => {
    const ms = blockPro ? p.models.filter((m) => !isPro(m)) : p.models;
    return (skipFirst ? ms.slice(1) : ms)[0] || "";
  };
  setVal("setLlmChatModel", pick(false));
  setVal("setLlmThinkModel", pick(true));
  if (p.embed) setVal("setLlmEmbedModel", p.embed);
}

$("#setLlmProvider").addEventListener("change", (e) => {
  applyProvider(e.target.value);
  // 切换供应商后自动拉取实时模型列表（静默，失败只更新提示）
  refreshModelList(true);
});

// 初始化供应商下拉（script 位于 body 末尾，DOM 已就绪）
fillProviderSelect();

/* ---------------- LLM 配置档案（一键切换 key/供应商） ---------------- */

async function loadLlmProfiles() {
  const sel = $("#llmProfileSelect");
  try {
    const r = await api("/api/llm_profiles");
    const current = sel.value;
    sel.innerHTML = '<option value="">配置档案（一键切换）…</option>';
    (r.profiles || []).forEach((p) => {
      const op = document.createElement("option");
      op.value = p.name;
      op.textContent = p.name;
      sel.appendChild(op);
    });
    if (current) sel.value = current;
  } catch (e) {
    /* 列表加载失败不阻断设置页 */
  }
}

$("#btnProfileSave").addEventListener("click", async () => {
  const name = (prompt("档案名称（同名覆盖；Key 显示为 sk-*** 时保留该档案原 Key）：") || "").trim();
  if (!name) return;
  const body = {
    name,
    llm_base_url: $("#setLlmBaseUrl").value.trim(),
    llm_api_key: $("#setLlmApiKey").value.trim(),
    llm_chat_model: $("#setLlmChatModel").value.trim(),
    llm_think_model: $("#setLlmThinkModel").value.trim(),
    llm_embed_model: $("#setLlmEmbedModel").value.trim(),
  };
  try {
    await api("/api/llm_profiles/" + encodeURIComponent(name), { method: "PUT", body });
    toast("档案「" + name + "」已保存");
    await loadLlmProfiles();
    $("#llmProfileSelect").value = name;
  } catch (e) {
    toast("档案保存失败：" + e.message, true);
  }
});

$("#btnProfileApply").addEventListener("click", async () => {
  const name = $("#llmProfileSelect").value;
  if (!name) {
    toast("先在下拉框选择一个档案", true);
    return;
  }
  try {
    await api("/api/llm_profiles/" + encodeURIComponent(name) + "/apply", { method: "POST" });
    toast("已切换到档案「" + name + "」，即时生效");
    await loadSettings();
  } catch (e) {
    toast("切换失败：" + e.message, true);
  }
});

$("#btnProfileDelete").addEventListener("click", async () => {
  const name = $("#llmProfileSelect").value;
  if (!name) {
    toast("先在下拉框选择一个档案", true);
    return;
  }
  if (!confirm("删除档案「" + name + "」？（不影响当前生效的配置）")) return;
  try {
    await api("/api/llm_profiles/" + encodeURIComponent(name), { method: "DELETE" });
    toast("档案已删除");
    await loadLlmProfiles();
  } catch (e) {
    toast("删除失败：" + e.message, true);
  }
});

async function loadSettings() {
  const s = await api("/api/settings");
  settingsSnapshot = s;
  for (const key in SET_FIELD_IDS) setVal(SET_FIELD_IDS[key], s[key]);
  // 按当前 base_url 自动选中供应商（匹配不到保持「自定义」）
  const matched = LLM_PROVIDERS.find((p) => p.base_url === s.llm_base_url);
  setVal("setLlmProvider", matched ? matched.id : "");
  await renderSettingsStatus();
  await loadLlmProfiles();
  // 已有 API key 时静默拉取实时模型列表（合并进候选）
  if (s.llm_api_key && !s.llm_mock) refreshModelList(true);
}

function setBadge(id, text, kind) {
  const el = $("#" + id);
  el.textContent = text;
  el.className = "badge badge-" + kind;
}

async function renderSettingsStatus() {
  let st = null;
  try {
    st = await api("/api/status");
  } catch (e) {
    return;
  }
  const svc = st.services || {};
  const llm = svc.llm || {};
  const llmOk = llm.configured && !llm.mock;
  setBadge("badgeLlm", llmOk ? "已配置" : "演示模式", llmOk ? "ok" : "warn");
  let llmDesc = llmOk
    ? "模型 " + (llm.model || "-") + "，已配置真实 API Key"
    : "未配置 API Key，回复为演示内容（保存后可测试）";
  // token 用量（本次运行累计，重启清零）
  const usage = llm.usage || {};
  const usageParts = Object.entries(usage).map(([m, b]) => {
    const fmt = (n) => (n >= 1000 ? (n / 1000).toFixed(1) + "k" : String(n));
    return `${m}: ↑${fmt(b.prompt)} ↓${fmt(b.completion)} (${b.calls}次)`;
  });
  if (usageParts.length) llmDesc += "｜用量 " + usageParts.join("；");
  $("#descLlm").textContent = llmDesc;
  const nap = svc.napcat || {};
  setBadge("badgeNapcat", nap.connected ? "已连接" : "未连接", nap.connected ? "ok" : "err");
  $("#descNapcat").textContent = nap.connected
    ? "WebSocket " + (nap.ws_url || "") + " 已连通"
    : "未连接（" + (nap.ws_url || "-") + "）——请确认 NapCat 已登录并开启 WS 服务器";
  const qd = svc.qdrant || {};
  setBadge("badgeVector", qd.available ? "可用" : "SQLite 降级", qd.available ? "ok" : "warn");
  $("#descVector").textContent = qd.available
    ? "Qdrant 向量检索可用"
    : "向量库不可用，记忆改用 SQLite 检索";
}

async function testSettings(target) {
  const isLlm = target === "llm";
  const btn = $("#" + (isLlm ? "btnTestLlm" : "btnTestNapcat"));
  btn.disabled = true;
  btn.textContent = "测试中…";
  try {
    const r = await api("/api/settings/test", { method: "POST", body: { target } });
    setBadge(isLlm ? "badgeLlm" : "badgeNapcat", r.ok ? "连接正常" : "连接失败", r.ok ? "ok" : "err");
    $("#" + (isLlm ? "descLlm" : "descNapcat")).textContent = r.message;
  } catch (e) {
    toast("测试失败：" + e.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = "测试连接";
  }
}

$("#btnTestLlm").addEventListener("click", () => testSettings("llm"));
$("#btnTestNapcat").addEventListener("click", () => testSettings("napcat"));

function collectSettings() {
  const out = {};
  for (const key in SET_FIELD_IDS) {
    const el = $("#" + SET_FIELD_IDS[key]);
    if (!el) continue;
    if (el.type === "checkbox") out[key] = el.checked;
    else if (el.type === "number") out[key] = el.value === "" ? null : Number(el.value);
    else out[key] = el.value;
  }
  return out;
}

async function saveSettings() {
  const body = collectSettings();
  for (const k in body) {
    if (body[k] === null) delete body[k];
  }
  const s = await api("/api/settings", { method: "PUT", body });
  settingsSnapshot = s;
  for (const key in SET_FIELD_IDS) setVal(SET_FIELD_IDS[key], s[key]);
  toast("napcat_qq" in body ? "设置已保存（NapCat 免扫码需 docker compose up -d 后生效）" : "设置已保存并即时生效");
  await renderSettingsStatus();
  // 保存后自动做连通性测试，所见即所得
  if (s.llm_api_key && !s.llm_mock) testSettings("llm");
  testSettings("napcat");
}

$("#btnSettingsSave").addEventListener("click", () => {
  saveSettings().catch((e) => toast("保存失败：" + e.message, true));
});

/* ---------------- QQ 接入页（自研 UI，不嵌 NapCat WebUI） ---------------- */

/* 状态唯一来源：/api/napcat/status（聚合端点，phase 状态机）
   phase: stopped / starting / connected / online / error */
const NAPCAT_PHASE_MAP = {
  online: ["已登录", "badge-ok"],
  connected: ["已连接", "badge-warn"],
  starting: ["启动中", "badge-warn"],
  stopped: ["未运行", "badge-err"],
  error: ["错误", "badge-err"],
};

async function loadQQ() {
  try {
    const st = await api("/api/napcat/status");
    renderNapcatState(st);
  } catch (e) {
    /* 状态接口失败时保持「检测中」 */
  }
}

function renderNapcatState(st) {
  const login = st.login_info || {};
  const botId = String(login.user_id || "");
  const botName = login.nickname || "";

  // 顶部 badge + 提示
  const badge = $("#qqBadge");
  const [label, cls] = NAPCAT_PHASE_MAP[st.phase] || ["未知", "badge-unknown"];
  badge.textContent = label;
  badge.className = "badge " + cls;
  $("#qqHint").textContent = st.status_text || "";

  // 状态卡（进程 + 登录信息合一）
  setVal("qqBotId", botId);
  setVal("qqBotName", botName);
  $("#qqConnState").value = st.connected ? "已连接" : "未连接";
  const modeLabel = { native: "Native（BotHeart 托管）", container: "内置（all-in-one 容器）", docker: "Docker（独立容器托管）" };
  $("#napcatProcessMode").value = modeLabel[st.mode] || st.mode;
  $("#napcatProcessStatus").value = st.status_text || "未知";
  $("#napcatProcessPid").value = st.pid || "-";
  $("#napcatProcessError").textContent = st.error ? "错误：" + st.error : "";
  // docker 独立容器模式：进程不由本进程托管，隐藏控制按钮
  $("#napcatProcessControls").style.display = st.mode === "docker" ? "none" : "";
  // 已登录时隐藏扫码卡，未登录才引导扫码
  $("#qrLoginCard").style.display = st.phase === "online" ? "none" : "";
}

$("#btnNapcatStart").addEventListener("click", async () => {
  toast("正在启动 NapCat…");
  try {
    const res = await api("/api/napcat/start", { method: "POST" });
    if (res.ok) {
      toast("NapCat 已启动 (PID: " + res.pid + ")");
      setTimeout(loadQQ, 2000);
    } else {
      toast("启动失败：" + (res.error || res.message || "未知"), true);
    }
  } catch (e) {
    toast("启动失败：" + e.message, true);
  }
});

$("#btnNapcatStop").addEventListener("click", async () => {
  try {
    await api("/api/napcat/stop", { method: "POST" });
    toast("NapCat 已停止");
    setTimeout(loadQQ, 1000);
  } catch (e) {
    toast("停止失败：" + e.message, true);
  }
});

$("#btnNapcatRestart").addEventListener("click", async () => {
  toast("正在重启 NapCat…");
  try {
    const res = await api("/api/napcat/restart", { method: "POST" });
    if (res.ok) {
      toast("NapCat 已重启");
      setTimeout(loadQQ, 2000);
    } else {
      toast("重启失败：" + (res.error || "未知"), true);
    }
  } catch (e) {
    toast("重启失败：" + e.message, true);
  }
});

$("#btnNapcatRefresh").addEventListener("click", loadQQ);

$("#btnLoadFriends").addEventListener("click", async () => {
  const container = $("#friendsList");
  container.innerHTML = '<p class="hint">加载中…</p>';
  try {
    const friends = await api("/api/napcat/friends");
    if (!friends || friends.length === 0) {
      container.innerHTML = '<p class="hint">没有好友或未登录。</p>';
      return;
    }
    container.innerHTML = friends.map(f => `
      <div class="list-item">
        <div class="list-item-head">
          <span class="list-item-title">${esc(f.nickname || f.remark || "未命名")}</span>
          <span class="badge badge-unknown">${esc(String(f.user_id))}</span>
        </div>
        <div class="list-item-body">
          ${f.remark ? `<p>备注：${esc(f.remark)}</p>` : ""}
        </div>
      </div>
    `).join("");
    toast("已加载 " + friends.length + " 个好友");
  } catch (e) {
    container.innerHTML = '<p class="hint" style="color: var(--err, #e74c3c)">加载失败：' + e.message + '</p>';
  }
});

$("#btnLoadGroups").addEventListener("click", async () => {
  const container = $("#groupsList");
  container.innerHTML = '<p class="hint">加载中…</p>';
  try {
    const groups = await api("/api/napcat/groups");
    if (!groups || groups.length === 0) {
      container.innerHTML = '<p class="hint">没有群或未登录。</p>';
      return;
    }
    container.innerHTML = groups.map(g => `
      <div class="list-item">
        <div class="list-item-head">
          <span class="list-item-title">${esc(g.group_name || "未命名")}</span>
          <span class="badge badge-unknown">${esc(String(g.group_id))}</span>
        </div>
        <div class="list-item-body">
          <p>成员：${g.member_count || "?"} / ${g.max_member_count || "?"}</p>
        </div>
      </div>
    `).join("");
    toast("已加载 " + groups.length + " 个群");
  } catch (e) {
    container.innerHTML = '<p class="hint" style="color: var(--err, #e74c3c)">加载失败：' + e.message + '</p>';
  }
});

// 扫码登录
let qrcodeTimer = null;

async function loadQrcode() {
  const container = $("#qrcodeContainer");
  const statusEl = $("#qrcodeStatus");
  const btnRefresh = $("#btnRefreshQrcode");
  container.innerHTML = '<span class="hint">获取中…</span>';
  try {
    const res = await api("/api/napcat/qrcode");
    if (res && res.png_base64) {
      container.innerHTML = `<img src="${res.png_base64}" style="width: 180px; height: 180px; image-rendering: pixelated;">`;
      btnRefresh.disabled = false;
      statusEl.textContent = "请用手机 QQ 扫码";
      // 轮询登录状态
      clearInterval(qrcodeTimer);
      qrcodeTimer = setInterval(async () => {
        try {
          const st = await api("/api/napcat/login_status");
          if (st && st.isLogin) {
            clearInterval(qrcodeTimer);
            qrcodeTimer = null;
            container.innerHTML = '<span class="hint" style="color: var(--ok, #2ecc71)">已登录</span>';
            statusEl.textContent = "";
            btnRefresh.disabled = true;
            loadQQ();
            toast("QQ 登录成功");
          }
        } catch (e) { /* 忽略轮询错误 */ }
      }, 2000);
    } else {
      container.innerHTML = '<span class="hint" style="color: var(--err)">获取失败</span>';
      statusEl.textContent = "请确认 NapCat 已启动";
    }
  } catch (e) {
    container.innerHTML = '<span class="hint" style="color: var(--err)">' + e.message + '</span>';
  }
}

$("#btnGetQrcode").addEventListener("click", loadQrcode);

$("#btnRefreshQrcode").addEventListener("click", async () => {
  const statusEl = $("#qrcodeStatus");
  const container = $("#qrcodeContainer");
  const clickedAt = Date.now() / 1000;
  try {
    await api("/api/napcat/refresh_qrcode", { method: "POST" });
    statusEl.textContent = "等待新二维码生成…";
    // 轮询直到拿到比点击时刻新的二维码（NapCat 刷新 API 触发后秒级生成）
    const deadline = clickedAt + 20;
    const poll = setInterval(async () => {
      try {
        const res = await api("/api/napcat/qrcode");
        if (res && res.png_base64 && res.mtime && res.mtime >= clickedAt - 1) {
          clearInterval(poll);
          loadQrcode();
        } else if (Date.now() / 1000 > deadline) {
          clearInterval(poll);
          statusEl.textContent = "新二维码生成超时，请重试或重启 NapCat";
        }
      } catch (e) { /* 轮询错误忽略 */ }
    }, 1500);
  } catch (e) {
    statusEl.textContent = "刷新失败";
  }
});

/* ---------------- 人设页 ---------------- */

let personaExamples = [];

function labelWrap(text, input) {
  const label = document.createElement("label");
  label.appendChild(document.createTextNode(text));
  label.appendChild(input);
  return label;
}

function renderExamples() {
  const box = $("#exampleList");
  box.innerHTML = "";
  personaExamples.forEach((ex, i) => {
    const row = document.createElement("div");
    row.className = "row example-row";
    const u = document.createElement("input");
    u.type = "text";
    u.placeholder = "用户说的话";
    u.value = ex.user;
    u.addEventListener("input", () => { personaExamples[i].user = u.value; });
    const b = document.createElement("input");
    b.type = "text";
    b.placeholder = "Bot 的回应";
    b.value = ex.bot;
    b.addEventListener("input", () => { personaExamples[i].bot = b.value; });
    const del = document.createElement("button");
    del.className = "btn btn-danger btn-sm";
    del.type = "button";
    del.textContent = "删除";
    del.addEventListener("click", () => {
      personaExamples.splice(i, 1);
      renderExamples();
    });
    row.appendChild(labelWrap("用户", u));
    row.appendChild(labelWrap("Bot", b));
    row.appendChild(del);
    box.appendChild(row);
  });
}

async function loadPersona() {
  const p = await api("/api/persona");
  setVal("pName", p.name);
  setVal("pEmoji", p.avatar_emoji);
  setVal("pGender", p.gender);
  setVal("pAge", p.age);
  setVal("pBackground", p.background);
  setVal("pPersonality", (p.personality || []).join("，"));
  setVal("pSpeechStyle", p.speech_style);
  setVal("pLikes", (p.likes || []).join("，"));
  setVal("pDislikes", (p.dislikes || []).join("，"));
  setVal("pHabits", (p.habits || []).join("，"));
  setVal("pRelationship", p.relationship);
  setVal("pRules", (p.rules || []).join("\n"));
  setVal("pConstitution", p.constitution || "");
  renderExamples();
  renderPersonaLayers(p);
  loadGrowth({ reset: true });
}

$("#btnAddExample").addEventListener("click", () => {
  personaExamples.push({ user: "", bot: "" });
  renderExamples();
});

$("#btnPersonaSave").addEventListener("click", () => {
  const card = {
    name: $("#pName").value.trim() || "心",
    avatar_emoji: $("#pEmoji").value.trim(),
    gender: $("#pGender").value.trim(),
    age: $("#pAge").value.trim(),
    background: $("#pBackground").value.trim(),
    personality: splitList($("#pPersonality").value),
    speech_style: $("#pSpeechStyle").value.trim(),
    likes: splitList($("#pLikes").value),
    dislikes: splitList($("#pDislikes").value),
    habits: splitList($("#pHabits").value),
    relationship: $("#pRelationship").value.trim(),
    dialogue_examples: personaExamples
      .filter((ex) => ex.user.trim() || ex.bot.trim())
      .map((ex) => ({ user: ex.user.trim(), bot: ex.bot.trim() })),
    rules: String($("#pRules").value || "").split("\n").map((x) => x.trim()).filter(Boolean),
    constitution: $("#pConstitution").value,
  };
  api("/api/persona", { method: "PUT", body: card })
    .then(() => toast("人设已保存"))
    .catch((e) => toast("保存失败：" + e.message, true));
});

/* ---------------- 成长记录（人格页内） ---------------- */

const GROWTH_STATUS = {
  active: { label: "生效", cls: "badge-ok", note: "已进入对话" },
  candidate: { label: "候选", cls: "badge-warn", note: "尚未生效，不注入" },
  retired: { label: "已退役", cls: "badge-unknown", note: "保留历史，不再注入" },
};

const GROWTH_EVENT_LABELS = {
  created: "建立",
  evidence: "追加证据",
  promoted: "晋升生效",
  retired: "退役",
  conditioned: "收窄适用条件",
  corrected: "用户纠正",
};

let growthCursor = null;
let growthItems = [];
let growthOpenId = "";
const growthDetailCache = new Map();

function renderPersonaLayers(persona) {
  const root = $("#growthRoot");
  if (!root) return;
  const principles = (persona.principles || []).filter(Boolean);
  root.textContent = principles.length
    ? principles.join("\n")
    : "（未写入人格根基；面板不提供修改入口，如需调整请直接编辑人设文件）";
  root.classList.toggle("is-empty", !principles.length);

  const base = $("#growthBase");
  const pieces = [
    (persona.personality || []).join("、"),
    persona.background,
    persona.speech_style,
    persona.constitution ? "已写入人格宪法（完整注入初始气质段）" : "",
  ].filter(Boolean);
  base.textContent = pieces.length ? pieces.join(" ｜ ") : "（未填写初始气质）";
}

function growthScopeText(item) {
  if (!item.person_id) return "历史群级 · 不生效";
  const scope = item.scope === "relation" ? "这层关系内" : item.scope || "未标注";
  return "适用：" + scope;
}

function growthStatusOf(item) {
  // 历史群级条目（person_id 为空）永不注入：直白标注，不冒充“生效”
  if (!item.person_id) {
    return { label: "历史群级 · 不生效", cls: "badge-unknown", note: "群聊历史条目，永不进入对话" };
  }
  return GROWTH_STATUS[item.status] || { label: item.status || "未知", cls: "badge-unknown", note: "" };
}

function growthItemHtml(item) {
  const status = growthStatusOf(item);
  const scope = growthScopeText(item);
  const meta = [
    "来源时间 " + fmtTime(item.created_at),
    "最近变更 " + fmtTime(item.updated_at),
    scope,
    "revision " + item.revision,
    "支持 " + (item.evidence_count || 0) + " · 反例 " + (item.counter_count || 0),
  ];
  const notes = [];
  if (item.condition) notes.push("仅当：" + item.condition);
  if (item.retired_reason) notes.push("变化原因：" + item.retired_reason);
  const open = growthOpenId === item.id;
  const canCorrect = item.status !== "retired" && Boolean(item.person_id);
  return '' +
    '<article class="growth-item" data-id="' + esc(item.id) + '" data-status="' + esc(item.status) + '">' +
      '<div class="growth-head">' +
        '<span class="badge ' + status.cls + '">' + esc(status.label) + "</span>" +
        '<span class="growth-status-note">' + esc(status.note) + "</span>" +
        '<span class="growth-scope">' + esc(scope) + "</span>" +
      "</div>" +
      '<p class="growth-content">' + esc(item.content || "") + "</p>" +
      '<p class="growth-meta">' + esc(meta.join(" ｜ ")) + "</p>" +
      (notes.length ? '<p class="growth-reason">' + esc(notes.join(" ｜ ")) + "</p>" : "") +
      '<div class="growth-actions row">' +
        '<button class="btn btn-sm" type="button" data-growth-act="evidence">' +
          (open ? "收起证据与变更" : "查看证据与变更") + "</button>" +
        (canCorrect
          ? '<button class="btn btn-sm btn-danger" type="button" data-growth-act="correct">撤销 / 纠正</button>'
          : '<span class="hint">' +
              esc(!item.person_id ? "历史群级条目不生效，仅可查看" : "已退役，不可再次纠正") +
            "</span>") +
      "</div>" +
      '<div class="growth-detail"' + (open ? "" : " hidden") + "></div>" +
    "</article>";
}

function growthEvidenceHtml(evidence) {
  if (!evidence.length) return '<p class="hint">没有登记证据。</p>';
  return evidence.map((ev) => {
    const role = ev.role === "counter" ? "反例" : "支持";
    return '<li class="growth-evidence">' +
      '<span class="badge ' + (ev.role === "counter" ? "badge-err" : "badge-ok") + '">' + role + "</span>" +
      '<span class="growth-evidence-time">' + esc(ev.at || "-") + "</span>" +
      (ev.valid ? "" : '<span class="badge badge-unknown">来源已失效</span>') +
      '<p>' + esc(ev.content || "（来源已删除）") + "</p>" +
      "</li>";
  }).join("");
}

function growthEventHtml(events) {
  if (!events.length) return '<p class="hint">没有变更事件。</p>';
  return events.map((ev) => {
    const label = GROWTH_EVENT_LABELS[ev.kind] || ev.kind;
    const parts = [];
    const detail = ev.detail || {};
    if (detail.from_status && detail.to_status) parts.push(detail.from_status + " → " + detail.to_status);
    if (detail.reason) parts.push(detail.reason);
    if (detail.condition) parts.push("条件：" + detail.condition);
    if (detail.replacement_id) parts.push("替代候选：" + detail.replacement_id);
    if (detail.role) parts.push(detail.role === "counter" ? "记为反例" : "记为支持");
    return '<li class="growth-event">' +
      '<span class="growth-event-rev">r' + esc(ev.revision) + "</span>" +
      '<span class="growth-event-kind">' + esc(label) + "</span>" +
      '<span class="growth-event-time">' + esc(ev.at || "-") + "</span>" +
      (parts.length ? '<span class="growth-event-detail">' + esc(parts.join(" ｜ ")) + "</span>" : "") +
      "</li>";
  }).join("");
}

function growthCorrectHtml(item) {
  return '<form class="growth-correct" data-id="' + esc(item.id) + '">' +
    '<p class="hint">纠正会立即退役该条（不再进入对话）。替代认识只落为待检验的候选，不会直接生效；这里不能修改人格根基。</p>' +
    '<label>纠正理由（必填）<input type="text" name="reason" maxlength="200" placeholder="例如：那只是那几天，不是长期兴趣"></label>' +
    '<label>替代认识（可选，成为新候选）<input type="text" name="replacement" maxlength="400" placeholder="留空表示只撤销，不提出替代"></label>' +
    '<div class="row"><button class="btn btn-primary btn-sm" type="submit">提交纠正</button></div>' +
  "</form>";
}

async function fillGrowthDetail(item) {
  const node = $$("#growthList .growth-item").find((el) => el.dataset.id === item.id);
  if (!node) return;
  const box = node.querySelector(".growth-detail");
  if (!box) return;
  const key = item.id + "@" + item.revision + "@" + item.status;
  box.innerHTML = '<p class="hint">正在读取证据…</p>';
  try {
    let data = growthDetailCache.get(key);
    if (!data) {
      data = await api("/api/growth/" + encodeURIComponent(item.id));
      growthDetailCache.set(key, data);
    }
    const detailItem = data.item || item;
    const canCorrect = detailItem.status !== "retired" && Boolean(detailItem.person_id);
    box.innerHTML =
      "<h4>证据（仅管理端可见，不进入对话与提示词）</h4>" +
      '<ul class="growth-evidence-list">' + growthEvidenceHtml(data.evidence || []) + "</ul>" +
      "<h4>变更事件</h4>" +
      '<ol class="growth-event-list">' + growthEventHtml(data.events || []) + "</ol>" +
      (canCorrect
        ? growthCorrectHtml(detailItem)
        : '<p class="hint">' +
            esc(!detailItem.person_id ? "历史群级条目不生效，只能查看。" : "该条已退役，只能查看。") +
          "</p>");
  } catch (e) {
    box.innerHTML = readErrorHtml(reasonOf(e));
  }
}

async function toggleGrowthDetail(itemId) {
  const node = $$("#growthList .growth-item").find((el) => el.dataset.id === itemId);
  if (!node) return;
  const box = node.querySelector(".growth-detail");
  const button = node.querySelector('[data-growth-act="evidence"]');
  if (growthOpenId === itemId && box && !box.hidden) {
    box.hidden = true;
    growthOpenId = "";
    if (button) button.textContent = "查看证据与变更";
    return;
  }
  const item = growthItems.find((x) => x.id === itemId);
  if (!item || !box) return;
  if (growthOpenId && growthOpenId !== itemId) {
    const prev = $$("#growthList .growth-item").find((el) => el.dataset.id === growthOpenId);
    if (prev) {
      const prevBox = prev.querySelector(".growth-detail");
      if (prevBox) prevBox.hidden = true;
      const prevBtn = prev.querySelector('[data-growth-act="evidence"]');
      if (prevBtn) prevBtn.textContent = "查看证据与变更";
    }
  }
  growthOpenId = itemId;
  box.hidden = false;
  if (button) button.textContent = "收起证据与变更";
  if (!box.innerHTML.trim()) await fillGrowthDetail(item);
}

/* 行内“撤销 / 纠正”不是死按钮：展开该条详情并把焦点放到理由输入框。 */
async function openGrowthCorrection(itemId) {
  const node = $$("#growthList .growth-item").find((el) => el.dataset.id === itemId);
  if (!node) return;
  const box = node.querySelector(".growth-detail");
  if (growthOpenId !== itemId || (box && box.hidden)) await toggleGrowthDetail(itemId);
  const input = node.querySelector('.growth-correct [name="reason"]');
  if (input) {
    input.focus();
    input.scrollIntoView({ block: "center", behavior: "smooth" });
  }
}

function renderGrowthList() {
  const list = $("#growthList");
  growthOpenId = "";
  if (!growthItems.length) {
    list.innerHTML = '<p class="hint">还没有成长记录。候选会在真实互动积累后出现；只有经过审查的条目才会生效。</p>';
    $("#btnGrowthMore").classList.add("hidden");
    return;
  }
  list.innerHTML = growthItems.map(growthItemHtml).join("");
  $("#btnGrowthMore").classList.toggle("hidden", !growthCursor);
}

async function loadGrowth({ reset = false } = {}) {
  const list = $("#growthList");
  const params = new URLSearchParams({ limit: "20" });
  const status = $("#growthStatus").value;
  if (status) params.set("status", status);
  const personId = $("#growthPersonId").value.trim();
  if (personId) params.set("person_id", personId);
  if (reset) {
    growthCursor = null;
    growthItems = [];
    growthDetailCache.clear();
    list.innerHTML = "<p class='hint'>正在读取成长记录…</p>";
  }
  if (!reset && growthCursor) params.set("cursor", growthCursor);
  try {
    const data = await api("/api/growth?" + params.toString());
    growthItems = reset ? data.items : growthItems.concat(data.items);
    growthCursor = data.next_cursor || null;
    renderGrowthList();
  } catch (e) {
    list.innerHTML = readErrorHtml(reasonOf(e));
    $("#btnGrowthMore").classList.add("hidden");
  }
}

async function submitGrowthCorrection(form) {
  const itemId = form.dataset.id;
  const item = growthItems.find((x) => x.id === itemId);
  const reasonInput = form.querySelector('[name="reason"]');
  const replacementInput = form.querySelector('[name="replacement"]');
  const button = form.querySelector('button[type="submit"]');
  const reason = String(reasonInput && reasonInput.value || "").trim();
  if (!reason) {
    toast("请先填写纠正理由", true);
    if (reasonInput) reasonInput.focus();
    return;
  }
  if (!item) {
    toast("条目已不在当前列表，正在刷新", true);
    await loadGrowth({ reset: true });
    return;
  }
  const replacement = String(replacementInput && replacementInput.value || "").trim();
  if (button) button.disabled = true;
  try {
    await api("/api/growth/" + encodeURIComponent(itemId) + "/correct", {
      method: "POST",
      body: {
        expected_revision: item.revision,
        reason,
        replacement: replacement || null,
      },
    });
    toast("已纠正并退役该条");
    await loadGrowth({ reset: true });
  } catch (e) {
    if (e.status === 409) {
      toast("这条已被更新，正在读取最新状态", true);
      await loadGrowth({ reset: true });
      return;
    }
    if (e.status === 404) {
      toast("这条已不存在，正在刷新", true);
      await loadGrowth({ reset: true });
      return;
    }
    toast("纠正失败：" + e.message, true);
    if (button) button.disabled = false;
  }
}

$("#btnGrowthQuery").addEventListener("click", () => loadGrowth({ reset: true }));
$("#btnGrowthRefresh").addEventListener("click", async () => {
  try {
    renderPersonaLayers(await api("/api/persona"));
  } catch (e) {
    toast("读取人设失败：" + reasonOf(e), true);
  }
  await loadGrowth({ reset: true });
});
$("#btnGrowthMore").addEventListener("click", () => loadGrowth());
$("#growthStatus").addEventListener("change", () => loadGrowth({ reset: true }));
$("#growthList").addEventListener("click", (event) => {
  const button = event.target.closest("[data-growth-act]");
  if (!button) return;
  const card = button.closest(".growth-item");
  if (!card) return;
  if (button.dataset.growthAct === "evidence") toggleGrowthDetail(card.dataset.id);
  if (button.dataset.growthAct === "correct") openGrowthCorrection(card.dataset.id);
});
$("#growthList").addEventListener("submit", (event) => {
  const form = event.target.closest(".growth-correct");
  if (!form) return;
  event.preventDefault();
  submitGrowthCorrection(form);
});

/* ---------------- 记忆页 ---------------- */


function srcText(m) {
  // 来源列：通道 + 来源消息数（有 source_message_id 时显示回溯）
  const chan = m.source_channel || "";
  const short = chan.split(":").slice(0, 2).join(":") + ":" + (chan.split(":").pop() || "");
  const ids = (m.source_message_id || "").split(",").filter(Boolean);
  return (short || "—") + (ids.length ? "（" + ids.length + " 条来源）" : "");
}
async function loadMemories() {
  const personId = $("#memPersonId").value.trim() || "global";
  const kind = $("#memKind").value;
  const status = $("#memStatus").value || "active";
  const limit = Number($("#memLimit").value) || 50;
  const qs = new URLSearchParams({ person_id: personId, status, limit: String(limit) });
  if (kind) qs.set("kind", kind);
  let rows;
  try {
    rows = await api("/api/memories?" + qs.toString());
  } catch (e) {
    /* 读不到就说明读不到，不把空态当成“没有记忆” */
    const wrap = $("#memRows");
    if (wrap) wrap.innerHTML = readErrorHtml(reasonOf(e));
    $("#memEmpty").classList.add("hidden");
    revealSeen($("#page-memories"));
    return;
  }
  const wrap = $("#memRows");
  wrap.innerHTML = "";
  const kindNames = { core: "核心", episodic: "事件", semantic: "语义" };
  rows.forEach((m) => {
    const card = document.createElement("div");
    card.className = "mem rv";
    const statusMark = m.status && m.status !== "active" ? "（" + esc(m.status) + "）" : "";
    card.innerHTML =
      "<div class='mb'>" +
      "<div class='meta'><b>" + esc(kindNames[m.kind] || m.kind) + statusMark + "</b>" +
      "<span class='imp'>重要度 " + esc(Number(m.importance || 0).toFixed(2)) + "</span>" +
      "<span>来源 " + esc(srcText(m)) + "</span>" +
      "<span>人物 " + esc(m.person_id) + "</span>" +
      "<span>" + esc(fmtTime(m.created_at)) + "</span>" +
      "</div>" +
      "<div class='body'>" + esc(m.content) + "</div>" +
      "<button class='del' type='button'>删除</button>" +
      "</div>";
    if (m.source_message_id) {
      /* 记忆有来源消息时给一条真实可达的入口：删除原文（消息/经历/记忆/成长联动） */
      const forget = document.createElement("button");
      forget.type = "button";
      forget.className = "mem-act";
      forget.textContent = "删除原文并清理";
      forget.addEventListener("click", () => void forgetFromMemory(m));
      card.querySelector(".meta").appendChild(forget);
    }
    card.querySelector(".del").addEventListener("click", async () => {
      try {
        await api("/api/memories/" + encodeURIComponent(m.id), { method: "DELETE" });
        toast("已删除");
        loadMemories();
        loadStatus();
        loadStoryFacts().catch((e) => console.warn("[BHStory] 记忆删除后事实刷新失败", e));
      } catch (e) {
        toast(e.message, true);
      }
    });
    wrap.appendChild(card);
  });
  $("#memEmpty").classList.toggle("hidden", rows.length > 0);
  revealSeen($("#page-memories"));
}

$("#btnMemoryQuery").addEventListener("click", () => {
  loadMemories();
});
$("#btnMemoryRefresh").addEventListener("click", () => {
  loadMemories();
});

/* ---------------- 删除原文并清理（记忆页 → POST /api/forget） ---------------- */

function parseIdList(text) {
  return Array.from(
    new Set(
      String(text || "")
        .split(/[\s,，、;；]+/)
        .map((s) => s.trim())
        .filter(Boolean)
    )
  );
}

/* 执行删除：默认两次确认（物理删除不可撤销）。返回 null 表示用户取消。 */
async function runForget(channelKey, messageIds) {
  const ids = Array.from(new Set((messageIds || []).filter(Boolean)));
  if (!channelKey) {
    toast("请先填写会话通道（channel key）", true);
    return null;
  }
  if (!ids.length) {
    toast("请先填写至少一个消息 ID", true);
    return null;
  }
  if (!window.confirm(
    "将物理删除 " + ids.length + " 条原文，以及由它整理出的经历与记忆，" +
    "并让只靠这些原文支撑的成长认识退役。\n确定继续？"))
    return null;
  if (!window.confirm("再次确认：删除后无法恢复（压缩摘要与人物画像需之后重新生成）。"))
    return null;
  const result = await api("/api/forget", {
    method: "POST",
    body: { channel_key: channelKey, message_ids: ids },
  });
  const fb = $("#forgetFeedback");
  const total =
    (result.messages || 0) + (result.memories || 0) +
    (result.experiences || 0) + (result.growth_items || 0);
  if (!total) {
    /* 全 0 说明没匹配到任何原文（已删过 / 通道或 id 不对）：不能提示"已删除" */
    if (fb) {
      fb.textContent = "没有匹配到需要删除的内容：请检查通道与消息 ID（可能已经删除过）。";
    }
    toast("没有匹配到需要删除的内容", true);
    return result;
  }
  if (fb) {
    fb.textContent =
      "已删除：消息 " + result.messages + " 条，记忆 " + result.memories + " 条，经历 " +
      result.experiences + " 条，成长条目 " + result.growth_items + " 条。";
  }
  toast("已删除原文并清理");
  loadMemories();
  return result;
}

async function forgetFromMemory(m) {
  const key = (m.source_channel || "").trim();
  /* source_message_id 可能是逗号拼接的多来源记忆，必须拆成多个 id 提交 */
  const ids = parseIdList(m.source_message_id);
  if (!ids.length) return;
  if (!key) {
    $("#forgetChannelKey").value = "";
    $("#forgetMessageIds").value = ids.join(", ");
    $("#forgetFeedback").textContent = "这条记忆没有记录来源通道，请先填写会话通道再提交。";
    toast("请先填写会话通道", true);
    return;
  }
  $("#forgetChannelKey").value = key;
  $("#forgetMessageIds").value = ids.join(", ");
  try {
    await runForget(key, ids);
  } catch (e) {
    $("#forgetFeedback").textContent = "删除失败：" + e.message;
    toast("删除失败：" + e.message, true);
  }
}

$("#btnForget").addEventListener("click", async () => {
  try {
    await runForget(
      $("#forgetChannelKey").value.trim(),
      parseIdList($("#forgetMessageIds").value)
    );
  } catch (e) {
    $("#forgetFeedback").textContent = "删除失败：" + e.message;
    toast("删除失败：" + e.message, true);
  }
});

/* ---------------- 人物页 ---------------- */

async function loadPersons() {
  const persons = await api("/api/persons");
  storyFacts.personCount = persons.length;
  syncStory();
  const box = $("#personList");
  box.innerHTML = "";
  if (!persons.length) {
    box.innerHTML = "<p class='muted'>还没有人物，先在下方新建一个吧。</p>";
    return;
  }
  const platformNames = { qq: "QQ", discord: "Discord", telegram: "Telegram" };
  persons.forEach((p) => {
    const card = document.createElement("div");
    card.className = "card person-card";
    let binds;
    if (p.bindings && p.bindings.length) {
      binds = p.bindings.map((b) =>
        "<span class='chip'>" +
        esc(platformNames[b.platform] || b.platform) + ":" + esc(b.external_id) +
        (b.name ? "（" + esc(b.name) + "）" : "") +
        (b.is_owner ? " 拥有者" : "") +
        " <a href='#' class='chip-del' data-bind='" + esc(b.platform) + "|" + esc(b.external_id) + "'>✕</a>" +
        "</span>").join(" ");
    } else {
      binds = "<span class='muted'>未绑定任何平台</span>";
    }
    const prof = p.profile || {};
    const profileHtml = prof.summary
      ? "<p class='profile-summary'>🎭 " + esc(prof.summary) +
        (prof.generated_at ? " <span class='muted'>（" + esc(fmtTime(prof.generated_at)) + " 更新）</span>" : "") +
        "</p>"
      : "";
    card.innerHTML =
      "<h3>" + esc(p.name) + " <span class='badge'>记忆 " + Number(p.memory_count || 0) + " 条</span></h3>" +
      profileHtml +
      "<p class='muted'>" + esc(p.note || "无备注") + "</p>" +
      "<div class='chips'>" + binds + "</div>" +
      "<details class='bind-detail'>" +
      "<summary>+ 绑定平台账号</summary>" +
      "<div class='row bind-row'>" +
      "<select class='bind-platform'>" +
      "<option value='qq'>QQ</option>" +
      "<option value='discord'>Discord</option>" +
      "<option value='telegram'>Telegram</option>" +
      "</select>" +
      "<input type='text' class='bind-eid' placeholder='外部 ID'>" +
      "<input type='text' class='bind-name' placeholder='显示名（可选）'>" +
      "<button class='btn btn-sm' type='button'>绑定</button>" +
      "</div>" +
      "</details>";
    card.querySelectorAll(".chip-del").forEach((a) => {
      a.addEventListener("click", async (e) => {
        e.preventDefault();
        const parts = a.dataset.bind.split("|");
        try {
          await api(
            "/api/persons/" + encodeURIComponent(p.id) +
            "/bindings/" + encodeURIComponent(parts[0]) + "/" + encodeURIComponent(parts[1]),
            { method: "DELETE" }
          );
          toast("已解绑");
          loadPersons().catch(() => {});
        } catch (err) {
          toast(err.message, true);
        }
      });
    });
    card.querySelector(".bind-row button").addEventListener("click", async () => {
      const platform = card.querySelector(".bind-platform").value;
      const eid = card.querySelector(".bind-eid").value.trim();
      const name = card.querySelector(".bind-name").value.trim();
      if (!eid) {
        toast("请填写外部 ID", true);
        return;
      }
      try {
        await api("/api/persons/" + encodeURIComponent(p.id) + "/bind", {
          method: "POST",
          body: { platform, external_id: eid, name },
        });
        toast("绑定成功");
        loadPersons().catch(() => {});
      } catch (err) {
        toast(err.message, true);
      }
    });
    box.appendChild(card);
  });
}

$("#btnPersonCreate").addEventListener("click", async () => {
  const name = $("#newPersonName").value.trim();
  const note = $("#newPersonNote").value.trim();
  if (!name) {
    toast("请填写名字", true);
    return;
  }
  try {
    await api("/api/persons", { method: "POST", body: { name, note } });
    $("#newPersonName").value = "";
    $("#newPersonNote").value = "";
    toast("已创建人物");
    loadPersons().catch(() => {});
  } catch (e) {
    toast(e.message, true);
  }
});

$("#btnPersonsRefresh").addEventListener("click", () => {
  loadPersons().catch((e) => toast(e.message, true));
});

/* ---------------- 插件页 ---------------- */

async function loadPlugins() {
  const plugins = await api("/api/plugins");
  const ul = $("#pluginList");
  ul.innerHTML = "";
  if (!plugins.length) {
    ul.innerHTML = "<li class='empty-state'>暂无插件，把插件放进 data/plugins 目录后刷新</li>";
    return;
  }
  plugins.forEach((pl) => {
    const li = document.createElement("li");
    li.className = "plugin-item";
    const label = document.createElement("label");
    label.className = "switch";
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.checked = Boolean(pl.enabled);
    cb.addEventListener("change", async () => {
      try {
        const r = await api("/api/plugins/" + encodeURIComponent(pl.name) + "/toggle", { method: "POST" });
        cb.checked = Boolean(r.enabled);
        toast("插件 " + pl.name + (r.enabled ? " 已启用" : " 已禁用"));
        loadRuntimeAuxMetrics(runtimeMetricsEpoch);
      } catch (e) {
        cb.checked = !cb.checked;
        toast(e.message, true);
      }
    });
    const slider = document.createElement("span");
    slider.className = "slider";
    label.appendChild(cb);
    label.appendChild(slider);
    const info = document.createElement("div");
    info.className = "plugin-info";
    info.innerHTML =
      "<b>" + esc(pl.name) + "</b> " +
      "<span class='muted'>v" + esc(pl.version || "-") + " · " + esc(pl.author || "未知作者") + "</span>" +
      "<p>" + esc(pl.description || "") + "</p>";
    li.appendChild(label);
    li.appendChild(info);
    ul.appendChild(li);
  });
}

$("#btnPluginsRefresh").addEventListener("click", () => {
  loadPlugins().catch((e) => toast(e.message, true));
});

/* ---------------- 审批页 ---------------- */

async function loadApprovals() {
  const status = $("#apprStatus").value;
  const list = await api("/api/approvals?limit=100" + (status ? "&status=" + status : ""));
  const tbody = $("#apprRows");
  tbody.innerHTML = "";
  $("#apprEmpty").classList.toggle("hidden", list.length > 0);
  list.forEach((it) => {
    const tr = document.createElement("tr");
    const when = new Date(it.created_at * 1000).toLocaleString("zh-CN");
    const args = JSON.stringify(it.args || {});
    const statusText = { pending: "待审批", approved: "已批准", rejected: "已拒绝", timeout: "已超时" }[it.status] || it.status;
    tr.innerHTML =
      "<td>" + esc(it.id) + "</td><td>" + esc(it.tool_name || "-") + "</td>" +
      "<td class='muted'><details><summary>" + esc(args.length > 60 ? args.slice(0, 60) + "…" : args) + "</summary><pre style='white-space:pre-wrap;word-break:break-all;margin:4px 0'>" + esc(JSON.stringify(it.args || {}, null, 2)) + "</pre></details></td>" +
      "<td class='muted'>" + esc(it.channel_key || "-") + "</td>" +
      "<td>" + esc(it.requester_name || it.requester_id || "-") + "</td>" +
      "<td class='muted'>" + when + "</td><td>" + statusText + "</td><td>";
    if (it.status === "pending") {
      const ok = document.createElement("button");
      ok.className = "btn btn-primary btn-sm";
      ok.textContent = "批准";
      ok.addEventListener("click", () => decideApproval(it.id, "approve"));
      const no = document.createElement("button");
      no.className = "btn btn-sm";
      no.textContent = "拒绝";
      no.addEventListener("click", () => decideApproval(it.id, "reject"));
      tr.lastChild.append(ok, no);
    }
    tbody.appendChild(tr);
  });
}

async function decideApproval(id, action) {
  try {
    await api("/api/approvals/" + id + "/decide", { method: "POST", body: { action } });
    toast(action === "approve" ? "已批准 " + id : "已拒绝 " + id);
    loadApprovals().catch(() => {});
  } catch (e) {
    toast(e.message, true);
  }
}

$("#btnApprovalsRefresh").addEventListener("click", () => {
  loadApprovals().catch((e) => toast(e.message, true));
});
$("#apprStatus").addEventListener("change", () => {
  loadApprovals().catch((e) => toast(e.message, true));
});

/* ---------------- 测试对话页 ---------------- */

/* 消息区空态：DOM 常驻一份，清空后要放回去，否则面板又变成一片黑 */
const CHAT_EMPTY_HTML =
  '<div class="screen-empty" id="chatEmpty">' +
  '<p class="se-main">这里还没有对话。</p>' +
  '<p class="se-next">从这里开始一次真实对话，记录会保存在本机。</p>' +
  "</div>";

function appendChat(role, text) {
  const box = $("#chatMessages");
  const empty = $("#chatEmpty");
  if (empty) empty.remove();
  const div = document.createElement("div");
  div.className = "bubble " + role;
  div.textContent = text;
  box.appendChild(div);
  box.scrollTop = box.scrollHeight;
  return div;
}

async function sendChat() {
  const input = $("#chatText");
  const text = input.value.trim();
  if (!text || input.disabled) return;
  appendChat("user", text);
  input.value = "";
  input.disabled = true;
  const sending = appendChat("bot", "…");
  let replied = false;
  try {
    const r = await api("/api/chat/test", { method: "POST", body: { text } });
    sending.textContent = r.reply || "（空回复）";
    replied = true;
  } catch (e) {
    /* 失败不抹掉这次输入：文本放回输入框，原因与下一步写在 bot 气泡里 */
    sending.textContent = "回复未完成：" + reasonOf(e) + "。输入内容仍可继续修改。";
    sending.classList.add("fail");
    if (!input.value.trim()) input.value = text;
  } finally {
    input.disabled = false;
    input.focus({ preventScroll: true });
  }
  /* 会话列表刷新是次要副作用：失败只留日志，绝不覆盖已成功的回复、也不恢复输入 */
  if (replied) {
    try {
      await loadHistory();
    } catch (e) {
      console.warn("[BHHistory] 会话列表刷新失败", e);
    }
    try {
      await loadStoryFacts();
    } catch (e) {
      console.warn("[BHStory] 对话后六层事实刷新失败", e);
    }
  }
}

$("#btnChatSend").addEventListener("click", sendChat);
$("#chatText").addEventListener("keydown", (e) => {
  if (e.key === "Enter") sendChat();
});
$("#btnChatClear").addEventListener("click", () => {
  $("#chatMessages").innerHTML = CHAT_EMPTY_HTML;
});

/* ---------------- 会话记录页 ---------------- */

let historyChannel = "";
let historyOldestTs = 0;

async function loadHistory() {
  let r;
  try {
    r = await api("/api/channels");
  } catch (e) {
    /* 会话列表读不到时保留已知计数，只在屏内说明失败 */
    const box = $("#historyChannels");
    if (box) box.innerHTML = readErrorHtml(reasonOf(e));
    return;
  }
  if (!Array.isArray(r)) {
    /* 接口给了非列表：不猜成空会话，屏内说明这次读到的内容不可用 */
    $("#historyChannels").innerHTML = readErrorHtml("会话列表格式异常");
    return;
  }
  storyFacts.sessionCount = r.length;
  syncStory();
  const box = $("#historyChannels");
  box.innerHTML = "";
  if (!r.length) {
    box.innerHTML = '<p class="empty-state">还没有会话。第一段对话会从这里开始。</p>';
    return;
  }
  for (const c of r) {
    const div = document.createElement("div");
    div.className = "channel-item" + (c.key === historyChannel ? " active" : "");
    const typeLabel = c.channel_type === "group" ? "群" : "私";
    const when = c.last_active
      ? new Date(c.last_active * 1000).toLocaleString("zh-CN", { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit" })
      : "";
    const name = document.createElement("span");
    name.className = "channel-name";
    name.textContent = `[${typeLabel}] ${c.channel_id}`;
    const sub = document.createElement("span");
    sub.className = "hint";
    sub.textContent = `${c.msg_count} 条 · ${when}`;
    div.appendChild(name);
    div.appendChild(sub);
    div.addEventListener("click", () => selectHistoryChannel(c.key));
    box.appendChild(div);
  }
}

function historyBubble(m) {
  const div = document.createElement("div");
  div.className = "bubble " + (m.role === "assistant" ? "bot" : "user");
  const meta = document.createElement("div");
  meta.className = "meta";
  const who = m.role === "assistant" ? "bot" : (m.sender_name || "用户");
  const when = m.ts ? new Date(m.ts * 1000).toLocaleString("zh-CN") : "";
  meta.textContent = `${who} · ${when}`;
  div.appendChild(meta);
  // 文本段进 body；图片渲染缩略图（点开原图）；其余类型追加占位标签
  const body = document.createElement("div");
  const segs = Array.isArray(m.segments) ? m.segments : [];
  let hasContent = false;
  if (m.content) {
    body.textContent = m.content;
    hasContent = true;
  }
  for (const seg of segs) {
    if (seg.type === "image" && seg.url) {
      const a = document.createElement("a");
      a.href = seg.url;
      a.target = "_blank";
      a.rel = "noopener";
      const img = document.createElement("img");
      img.className = "hist-img";
      img.src = seg.url;
      img.loading = "lazy";
      img.alt = "图片";
      a.appendChild(img);
      div.appendChild(a);
      hasContent = true;
    } else if (seg.type !== "text" && seg.type !== "image") {
      const tag = document.createElement("span");
      tag.className = "hint";
      tag.textContent = `[${seg.text || seg.type}]`;
      div.appendChild(tag);
      hasContent = true;
    }
  }
  if (hasContent) div.appendChild(body);
  else {
    body.textContent = "[空消息]";
    div.appendChild(body);
  }
  return div;
}

async function loadHistoryMessages(older) {
  const qs = new URLSearchParams({ channel_key: historyChannel, limit: "50" });
  if (older && historyOldestTs > 0) qs.set("before_ts", String(historyOldestTs));
  const r = await api("/api/messages?" + qs.toString());
  const box = $("#historyMessages");
  const items = (r.items || []).slice().reverse(); // 接口倒序 → 渲染正序
  if (!older) {
    box.innerHTML = "";
    if (!items.length) {
      box.innerHTML =
        '<div class="screen-empty">' +
        '<p class="se-main">该通道暂无消息</p>' +
        '<p class="se-next">换个通道看看，或回到「测试对话」说一句。</p>' +
        "</div>";
    }
  }
  const prevHeight = box.scrollHeight;
  const frag = document.createDocumentFragment();
  items.forEach((m) => frag.appendChild(historyBubble(m)));
  if (older) {
    box.insertBefore(frag, box.firstChild);
    box.scrollTop = box.scrollHeight - prevHeight; // 保持视口不跳
  } else {
    box.appendChild(frag);
    box.scrollTop = box.scrollHeight;
  }
  if (items.length) {
    const oldest = r.items[r.items.length - 1];
    historyOldestTs = oldest.ts || 0;
  }
  $("#btnHistoryMore").classList.toggle("hidden", !r.has_more);
}

async function selectHistoryChannel(key) {
  historyChannel = key;
  historyOldestTs = 0;
  $("#historyMessages").innerHTML = '<p class="hint">正在读取消息…</p>';
  $("#btnHistoryMore").classList.add("hidden");
  try {
    await loadHistoryMessages(false);
  } catch (e) {
    $("#historyMessages").innerHTML = readErrorHtml(reasonOf(e));
  }
  loadHistory(); // 刷新通道高亮
}

$("#btnHistoryRefresh").addEventListener("click", () => {
  loadHistory();
  if (historyChannel) {
    loadHistoryMessages(false).catch((e) => {
      $("#historyMessages").innerHTML = readErrorHtml(reasonOf(e));
    });
  }
});
$("#btnHistoryMore").addEventListener("click", () => {
  loadHistoryMessages(true).catch((e) => toast(readFailed(reasonOf(e)), true));
});

/* ---------------- 任务板页 ---------------- */

const TASK_STATUS_LABELS = {
  todo: ["待认领", "badge-unknown"],
  claimed: ["已认领", "badge-warn"],
  in_progress: ["进行中", "badge-ok"],
  blocked: ["阻塞", "badge-err"],
  done: ["已完成", "badge-ok"],
  cancelled: ["已取消", "badge-unknown"],
};
const TASK_PRIORITY_LABELS = { high: "高", normal: "中", low: "低" };
let taskCache = new Map();
let editingTask = null;

function taskStatusOptions(current) {
  return Object.keys(TASK_STATUS_LABELS).map((key) => {
    const label = TASK_STATUS_LABELS[key][0];
    return "<option value='" + key + "'" + (key === current ? " selected" : "") + ">" + label + "</option>";
  }).join("");
}

function taskDue(ts) {
  if (!ts) return "—";
  return new Date(ts * 1000).toLocaleDateString("zh-CN");
}

function taskDateInput(ts) {
  if (!ts) return "";
  const d = new Date(ts * 1000);
  return d.getFullYear() + "-" + String(d.getMonth() + 1).padStart(2, "0") + "-" + String(d.getDate()).padStart(2, "0");
}

function safeTaskUrl(raw) {
  try {
    const url = new URL(raw, window.location.origin);
    return url.protocol === "http:" || url.protocol === "https:" ? url.href : "";
  } catch (e) {
    return "";
  }
}

function openTaskEdit(taskId) {
  const task = taskCache.get(taskId);
  if (!task) return;
  editingTask = task;
  $("#taskEditHeading").textContent = "编辑 " + task.id;
  const meta = [];
  if (task.source) meta.push("来源：" + task.source);
  if (task.created_at) meta.push("创建：" + new Date(task.created_at * 1000).toLocaleString("zh-CN"));
  $("#taskEditMeta").textContent = meta.join(" ｜ ");
  $("#taskEditTitle").value = task.title || "";
  $("#taskEditDesc").value = task.description || "";
  $("#taskEditStatus").innerHTML = taskStatusOptions(task.status);
  $("#taskEditPriority").value = task.priority || "normal";
  $("#taskEditAssignee").value = task.assignee_name || "";
  $("#taskEditDue").value = taskDateInput(task.due_at);
  $("#taskEditTags").value = (task.tags || []).join(", ");
  $("#taskEditUrl").value = task.external_url || "";
  $("#taskEditModal").classList.remove("hidden");
  $("#taskEditTitle").focus();
}

function closeTaskEdit() {
  $("#taskEditModal").classList.add("hidden");
  editingTask = null;
}

async function saveTaskEdit() {
  if (!editingTask) return;
  const taskId = editingTask.id;
  const title = $("#taskEditTitle").value.trim();
  if (!title) { toast("标题不能为空", true); return; }
  const assignee = $("#taskEditAssignee").value.trim();
  const body = {
    title,
    description: $("#taskEditDesc").value.trim(),
    priority: $("#taskEditPriority").value,
    status: $("#taskEditStatus").value,
    due: $("#taskEditDue").value,
    tags: $("#taskEditTags").value.split(/[,，、]/).map((x) => x.trim()).filter(Boolean),
    external_url: $("#taskEditUrl").value.trim(),
  };
  // 认领人未改动时不回传，避免把 person_id 重新按姓名解析。
  if (assignee !== (editingTask.assignee_name || "")) body.assignee = assignee;
  await api("/api/tasks/" + encodeURIComponent(taskId), { method: "PATCH", body });
  toast("已保存 " + taskId);
  closeTaskEdit();
  await loadTasks();
}

async function loadTasks() {
  const params = new URLSearchParams();
  const status = $("#taskStatusFilter").value;
  const q = $("#taskSearch").value.trim();
  if (status) params.set("status", status);
  if (q) params.set("q", q);
  params.set("include_cancelled", "true");
  const data = await api("/api/tasks?" + params.toString());
  const tasks = data.tasks || [], stats = data.stats || { counts: {} };
  taskCache = new Map(tasks.map((t) => [t.id, t]));
  $("#taskStats").textContent =
    "共 " + (stats.total || 0) + " ｜ 待认领 " + (stats.counts.todo || 0) +
    " ｜ 进行中 " + (stats.counts.in_progress || 0) +
    " ｜ 已完成 " + (stats.counts.done || 0) +
    " ｜ 逾期 " + (stats.overdue || 0);
  $("#taskRows").innerHTML = tasks.map((t) => {
    const [label, cls] = TASK_STATUS_LABELS[t.status] || [t.status, "badge-unknown"];
    const tags = (t.tags || []).length ? "<div class='hint'>" + t.tags.map(esc).join("、") + "</div>" : "";
    const safeUrl = safeTaskUrl(t.external_url);
    const link = safeUrl
      ? "<div class='hint'><a href='" + esc(safeUrl) + "' target='_blank' rel='noopener'>链接</a></div>"
      : "";
    const desc = t.description
      ? "<div class='hint'>" + esc(t.description.slice(0, 80)) + (t.description.length > 80 ? "…" : "") + "</div>"
      : "";
    return "<tr>" +
      "<td><code>" + esc(t.id) + "</code></td>" +
      "<td>" + esc(t.title) + desc + tags + link + "</td>" +
      "<td><span class='badge " + cls + "'>" + esc(label) + "</span></td>" +
      "<td>" + (TASK_PRIORITY_LABELS[t.priority] || esc(t.priority)) + "</td>" +
      "<td>" + esc(t.assignee_name || "—") + "</td>" +
      "<td>" + taskDue(t.due_at) + "</td>" +
      "<td><div class='row' style='margin:0;gap:6px;'>" +
        "<select data-task-status='" + esc(t.id) + "' style='width:auto;'>" + taskStatusOptions(t.status) + "</select>" +
        "<button class='btn' type='button' data-task-edit='" + esc(t.id) + "'>编辑</button>" +
        "<button class='btn' type='button' data-task-del='" + esc(t.id) + "'>删除</button>" +
      "</div></td>" +
      "</tr>";
  }).join("");
  $("#taskEmpty").classList.toggle("hidden", tasks.length > 0);
}

async function updateTaskStatus(taskId, status) {
  await api("/api/tasks/" + encodeURIComponent(taskId), { method: "PATCH", body: { status } });
  toast("已更新 " + taskId);
  await loadTasks();
}

async function deleteTask(taskId) {
  if (!confirm("确定删除任务 " + taskId + "？")) return;
  await api("/api/tasks/" + encodeURIComponent(taskId), { method: "DELETE" });
  toast("已删除 " + taskId);
  await loadTasks();
}

async function createTask() {
  const title = $("#taskNewTitle").value.trim();
  if (!title) { toast("请填写任务标题", true); return; }
  await api("/api/tasks", {
    method: "POST",
    body: {
      title,
      priority: $("#taskNewPriority").value,
      due: $("#taskNewDue").value,
      assignee: $("#taskNewAssignee").value.trim(),
    },
  });
  $("#taskNewTitle").value = "";
  $("#taskNewDue").value = "";
  $("#taskNewAssignee").value = "";
  toast("任务已创建");
  await loadTasks();
}

async function importTaskFile(file) {
  const text = await file.text();
  const result = await api("/api/tasks/import", { method: "POST", body: { markdown: text } });
  const summary = "新建 " + result.created.length + "，更新 " + result.updated.length;
  if (result.errors && result.errors.length) {
    toast(summary + "；" + result.errors.slice(0, 2).join("；"), true);
  } else {
    toast(summary);
  }
  await loadTasks();
}

async function downloadTaskFile(path, filename) {
  const headers = token ? { Authorization: "Bearer " + token } : {};
  const resp = await fetch(path, { headers });
  if (!resp.ok) throw new Error("下载失败：" + resp.status);
  const blob = await resp.blob();
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(a.href), 1000);
}

$("#taskRows").addEventListener("change", (e) => {
  const sel = e.target.closest("select[data-task-status]");
  if (!sel) return;
  updateTaskStatus(sel.dataset.taskStatus, sel.value).catch(async (err) => {
    toast(err.message, true);
    await loadTasks().catch(() => {});
  });
});
$("#taskRows").addEventListener("click", (e) => {
  const editBtn = e.target.closest("button[data-task-edit]");
  if (editBtn) { openTaskEdit(editBtn.dataset.taskEdit); return; }
  const btn = e.target.closest("button[data-task-del]");
  if (btn) deleteTask(btn.dataset.taskDel).catch((err) => toast(err.message, true));
});
$("#btnTaskEditCancel").addEventListener("click", closeTaskEdit);
$("#btnTaskEditSave").addEventListener("click", () => saveTaskEdit().catch((err) => toast(err.message, true)));
$("#taskEditModal").addEventListener("click", (e) => {
  if (e.target.id === "taskEditModal") closeTaskEdit();
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && !$("#taskEditModal").classList.contains("hidden")) closeTaskEdit();
});
$("#btnTaskRefresh").addEventListener("click", () => loadTasks().catch((e) => toast(e.message, true)));
$("#btnTaskFilter").addEventListener("click", () => loadTasks().catch((e) => toast(e.message, true)));
$("#taskSearch").addEventListener("keydown", (e) => {
  if (e.key === "Enter") loadTasks().catch((err) => toast(err.message, true));
});
$("#btnTaskCreate").addEventListener("click", () => createTask().catch((e) => toast(e.message, true)));
$("#btnTaskImport").addEventListener("click", () => $("#taskImportFile").click());
$("#taskImportFile").addEventListener("change", (e) => {
  const file = e.target.files && e.target.files[0];
  if (file) importTaskFile(file).catch((err) => toast(err.message, true));
  e.target.value = "";
});
$("#btnTaskBoard").addEventListener("click", () => {
  downloadTaskFile("/api/tasks/board.md", "BOARD.md").catch((e) => toast(e.message, true));
});
$("#btnTaskTemplate").addEventListener("click", () => {
  downloadTaskFile("/api/tasks/template.md", "TASKS_TEMPLATE.md").catch((e) => toast(e.message, true));
});

/* ---------------- 日志页 ---------------- */

let logKind = "run"; // "run" 运行日志 | "chat" 聊天记录

async function loadLogs() {
  const url = logKind === "chat" ? "/api/logs/chat" : "/api/logs";
  const r = await api(url + "?lines=200");
  $("#logContent").textContent = r.lines || "（暂无日志）";
}

function refreshLogTimer() {
  clearInterval(logTimer);
  if (currentTab === "logs" && $("#logAuto").checked) {
    logTimer = setInterval(() => loadLogs().catch(() => {}), 5000);
  }
}

$("#logTabs").addEventListener("click", (e) => {
  const btn = e.target.closest(".seg-btn");
  if (!btn) return;
  logKind = btn.dataset.kind;
  $$("#logTabs .seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
  loadLogs().catch(() => {});
  refreshLogTimer();
});

$("#logAuto").addEventListener("change", refreshLogTimer);
$("#btnLogsRefresh").addEventListener("click", () => {
  loadLogs().catch((e) => toast(e.message, true));
});

/* ---------------- 登录弹窗 ---------------- */

function showLogin() {
  $("#loginModal").classList.remove("hidden");
  setTimeout(() => $("#loginToken").focus({ preventScroll: true }), 50);
}

function hideLogin() {
  $("#loginModal").classList.add("hidden");
  $("#loginToken").value = "";
}

$("#btnLoginOk").addEventListener("click", () => {
  const t = $("#loginToken").value.trim();
  token = t;
  if (t) localStorage.setItem(TOKEN_KEY, t);
  else localStorage.removeItem(TOKEN_KEY);
  hideLogin();
  toast(token ? "已保存令牌" : "已清除令牌（免鉴权模式）");
  switchTab(currentTab);
});

$("#btnLoginCancel").addEventListener("click", hideLogin);
$("#loginToken").addEventListener("keydown", (e) => {
  if (e.key === "Enter") $("#btnLoginOk").click();
});
$("#btnLogin").addEventListener("click", showLogin);

/* ---------------- 启动 ---------------- */

/* 首屏状态读取自己处理失败（屏内文案 + 页头连接徽标），不再向调用方抛错 */
loadStatus();

/* ---------------- QQ 管理（以机器人身份直接管理 QQ） ---------------- */

const QQ_FACE_EMOJI = { 4: "😏", 5: "😢", 6: "☺️", 8: "😴", 9: "😭", 11: "😠", 12: "😜", 13: "😁", 14: "🙂", 15: "😞", 16: "😎" };
let qqChats = [];
let qqCurrent = null; // {type, id, name}
let qqEarliestSeq = 0;
let qqPendingImages = []; // base64（不含 data: 前缀）
let qqPendingFaces = []; // QQ 小黄脸 id

async function loadQqAdmin() {
  await Promise.all([loadQqRequests(), loadQqChatList(), loadQqAccount()]);
}

/* ---- QQ 账号形象 ---- */

async function loadQqAccount() {
  const hint = $("#qqAccountHint");
  if (!hint) return;
  try {
    const r = await api("/api/qq/account");
    hint.textContent = r.connected
      ? `当前登录：${r.bot_name || "未知"}（${r.bot_id}）· 留空的字段不修改`
      : "NapCat 未连接，无法修改账号形象";
  } catch (e) {
    hint.textContent = "读取登录态失败：" + e.message;
  }
}

async function saveQqAccount() {
  const nickname = $("#qqNickname").value.trim();
  const signature = $("#qqSignature").value.trim();
  const statusVal = $("#qqOnlineStatus").value;
  const avatar = $("#qqAvatar").value.trim();
  if (!nickname && !signature && !statusVal && !avatar) {
    toast("没有要修改的字段", true);
    return;
  }
  const body = {};
  if (nickname) body.nickname = nickname;
  if (signature) body.signature = signature;
  if (statusVal) body.online_status = parseInt(statusVal, 10);
  if (avatar) body.avatar = avatar;
  try {
    const r = await api("/api/qq/account", { method: "PUT", body });
    if (r.ok) {
      toast("账号形象已更新");
      $("#qqNickname").value = "";
      $("#qqSignature").value = "";
      $("#qqOnlineStatus").value = "";
      $("#qqAvatar").value = "";
    } else {
      const failed = Object.entries(r.results || {}).filter(([, v]) => !v).map(([k]) => k);
      toast(failed.length ? "部分失败：" + failed.join("、") : "账号形象已更新", failed.length > 0);
    }
  } catch (e) {
    toast(e.message, true);
  }
}
$("#btnQqAccountSave").addEventListener("click", () => saveQqAccount().catch((e) => toast(e.message, true)));

/* ---- 好友 / 群申请 ---- */

async function loadQqRequests() {
  const hint = $("#qqReqHint");
  const list = $("#qqReqList");
  hint.textContent = "加载中…";
  list.innerHTML = "";
  try {
    const r = await api("/api/qq/requests");
    const reqs = r.requests || [];
    if (!reqs.length) {
      hint.textContent = "";
      list.innerHTML = '<p class="empty-state">暂无申请记录</p>';
      return;
    }
    hint.textContent = `共 ${reqs.length} 条申请记录。`;
    reqs.forEach(renderQqRequest);
  } catch (e) {
    hint.textContent = "加载失败：" + e.message;
  }
}

function renderQqRequest(req) {
  const list = $("#qqReqList");
  const item = document.createElement("div");
  item.className = "channel-item";
  const kindLabel = req.kind === "friend" ? "好友申请" : req.sub_type === "invite" ? "邀请入群" : "入群申请";
  const title = document.createElement("div");
  title.className = "channel-name";
  const who = `${req.nickname || ""}（${req.user_id}）`;
  const where = req.kind === "group" ? ` → ${req.group_name || req.group_id}` : "";
  title.textContent = `[${kindLabel}] ${who}${where}`;
  const sub = document.createElement("div");
  sub.className = "hint";
  const time = req.time ? new Date(req.time * 1000).toLocaleString() : "";
  sub.textContent = [req.comment && "留言：" + req.comment, req.source, time].filter(Boolean).join("　");
  item.appendChild(title);
  item.appendChild(sub);
  if (req.handled) {
    const done = document.createElement("span");
    done.className = "badge";
    done.textContent = "已处理";
    item.appendChild(done);
  } else {
    const row = document.createElement("div");
    row.className = "row";
    const ok = document.createElement("button");
    ok.className = "btn btn-primary";
    ok.textContent = "同意";
    ok.onclick = () => handleQqRequest(req, true);
    const no = document.createElement("button");
    no.className = "btn";
    no.textContent = "拒绝";
    no.onclick = () => handleQqRequest(req, false);
    row.appendChild(ok);
    row.appendChild(no);
    item.appendChild(row);
  }
  list.appendChild(item);
}

async function handleQqRequest(req, approve) {
  let remark = "";
  let reason = "";
  if (approve && req.kind === "friend") remark = (prompt("备注（可留空）：") || "").trim();
  if (!approve && req.kind === "group") reason = (prompt("拒绝理由（可留空）：") || "").trim();
  try {
    await api("/api/qq/requests/handle", {
      method: "POST",
      body: { kind: req.kind, flag: req.flag, sub_type: req.sub_type || "", approve, remark, reason },
    });
    toast(approve ? "已同意" : "已拒绝");
    await loadQqRequests();
  } catch (e) {
    toast("处理失败：" + e.message, true);
  }
}

/* ---- 会话聊天 ---- */

async function loadQqChatList() {
  const list = $("#qqChatList");
  list.innerHTML = "";
  try {
    const r = await api("/api/qq/chats");
    qqChats = r.chats || [];
    renderQqChatList();
  } catch (e) {
    list.textContent = "加载失败：" + e.message;
  }
}

function renderQqChatList() {
  const filter = ($("#qqChatFilter").value || "").trim().toLowerCase();
  const list = $("#qqChatList");
  list.innerHTML = "";
  const shown = qqChats.filter((c) => !filter || c.name.toLowerCase().includes(filter) || c.id.includes(filter));
  shown.slice(0, 200).forEach((chat) => {
    const item = document.createElement("div");
    item.className =
      "channel-item" + (qqCurrent && qqCurrent.type === chat.type && qqCurrent.id === chat.id ? " active" : "") +
      (chat.denied ? " denied" : "");
    const name = document.createElement("div");
    name.className = "channel-name";
    name.textContent = (chat.type === "group" ? "👥 " : "👤 ") + chat.name;
    const sub = document.createElement("div");
    sub.className = "hint";
    sub.textContent = chat.id + (chat.member_count ? `　${chat.member_count}人` : "");
    const allow = document.createElement("label");
    allow.className = "chat-allow";
    allow.title = "允许 bot 在该会话回复（默认禁止）";
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.checked = !chat.denied;
    cb.addEventListener("change", async () => {
      try {
        const r = await api(`/api/qq/chats/${chat.type}/${chat.id}/permission`, {
          method: "PUT",
          body: { denied: !cb.checked },
        });
        chat.denied = r.denied;
        item.classList.toggle("denied", r.denied);
        toast(r.denied ? `已禁用：${chat.name}` : `已允许：${chat.name}`);
      } catch (e) {
        cb.checked = !cb.checked;
        toast("设置失败：" + e.message, true);
      }
    });
    allow.appendChild(cb);
    allow.appendChild(document.createTextNode("允许"));
    item.appendChild(name);
    item.appendChild(sub);
    item.appendChild(allow);
    item.onclick = (e) => {
      if (e.target.closest(".chat-allow")) return;
      selectQqChat(chat);
    };
    list.appendChild(item);
  });
  if (shown.length > 200) {
    const more = document.createElement("p");
    more.className = "hint";
    more.textContent = `共 ${shown.length} 个会话，仅显示前 200 个，请用搜索缩小范围。`;
    list.appendChild(more);
  }
}

$("#qqChatFilter").addEventListener("input", renderQqChatList);

async function selectQqChat(chat) {
  qqCurrent = chat;
  qqEarliestSeq = 0;
  $("#qqChatTitle").textContent = (chat.type === "group" ? "群聊：" : "私聊：") + chat.name;
  renderQqChatList();
  await loadQqHistory(false);
}

async function loadQqHistory(older) {
  if (!qqCurrent) return;
  const box = $("#qqChatMessages");
  const qs = older && qqEarliestSeq ? `?before_seq=${qqEarliestSeq}` : "";
  try {
    const r = await api(`/api/qq/chats/${qqCurrent.type}/${qqCurrent.id}/history${qs}`);
    // NapCat 返回顺序不按新旧保证（实测旧→新），统一按 seq 升序排列；翻页锚点取最旧一条
    const msgs = (r.messages || [])
      .slice()
      .sort((a, b) => (a.message_seq || a.time || 0) - (b.message_seq || b.time || 0));
    if (msgs.length && msgs[0].message_seq) qqEarliestSeq = msgs[0].message_seq;
    if (older) {
      const frag = document.createDocumentFragment();
      msgs.forEach((m) => frag.appendChild(buildQqBubble(m)));
      box.insertBefore(frag, box.firstChild);
    } else {
      box.innerHTML = "";
      msgs.forEach((m) => box.appendChild(buildQqBubble(m)));
      box.scrollTop = box.scrollHeight;
    }
    $("#btnQqHistoryMore").classList.toggle("hidden", msgs.length === 0);
  } catch (e) {
    toast("聊天记录加载失败：" + e.message, true);
  }
}

$("#btnQqHistoryMore").addEventListener("click", () => loadQqHistory(true));

function buildQqBubble(m) {
  const b = document.createElement("div");
  b.className = "bubble " + (m.is_self ? "user" : "bot");
  const meta = document.createElement("div");
  meta.className = "meta";
  const time = m.time ? new Date(m.time * 1000).toLocaleString() : "";
  meta.textContent = `${m.sender_name || m.sender_id}　${time}`;
  b.appendChild(meta);
  (m.segments || []).forEach((seg) => {
    if (seg.type === "text") {
      b.appendChild(document.createTextNode(seg.text));
    } else if (seg.type === "image" && seg.url) {
      const img = document.createElement("img");
      img.src = seg.url;
      img.style.maxWidth = "220px";
      img.style.borderRadius = "8px";
      img.style.display = "block";
      img.style.marginTop = "4px";
      img.referrerPolicy = "no-referrer";
      b.appendChild(img);
    } else if (seg.type === "face") {
      b.appendChild(document.createTextNode(QQ_FACE_EMOJI[seg.id] || `[表情${seg.id}]`));
    } else if (seg.type === "at") {
      b.appendChild(document.createTextNode(`@${seg.qq} `));
    } else if (seg.type === "reply") {
      const r = document.createElement("div");
      r.className = "hint";
      r.textContent = "↩ 回复了一条消息";
      b.appendChild(r);
    } else {
      b.appendChild(document.createTextNode(seg.label || "[?]"));
    }
  });
  return b;
}

function updateQqPendingHint() {
  const parts = [];
  if (qqPendingImages.length) parts.push(`待发图片 ${qqPendingImages.length} 张`);
  if (qqPendingFaces.length) parts.push("待发表情 " + qqPendingFaces.map((i) => QQ_FACE_EMOJI[i] || i).join(""));
  $("#qqPendingHint").textContent = parts.join("　");
}

$("#qqFaceSelect").addEventListener("change", (e) => {
  if (e.target.value) {
    qqPendingFaces.push(Number(e.target.value));
    e.target.value = "";
    updateQqPendingHint();
  }
});

$("#btnQqChatImage").addEventListener("click", () => $("#qqChatImage").click());

$("#qqChatImage").addEventListener("change", (e) => {
  const file = e.target.files[0];
  e.target.value = "";
  if (!file) return;
  if (file.size > 10 * 1024 * 1024) {
    toast("图片不能超过 10MB", true);
    return;
  }
  const reader = new FileReader();
  reader.onload = () => {
    qqPendingImages.push(String(reader.result).split(",")[1] || "");
    updateQqPendingHint();
  };
  reader.readAsDataURL(file);
});

async function sendQqMessage() {
  if (!qqCurrent) {
    toast("先选择左侧会话", true);
    return;
  }
  const text = $("#qqChatText").value.trim();
  if (!text && !qqPendingImages.length && !qqPendingFaces.length) return;
  const btn = $("#btnQqChatSend");
  btn.disabled = true;
  try {
    await api(`/api/qq/chats/${qqCurrent.type}/${qqCurrent.id}/send`, {
      method: "POST",
      body: { text, images: qqPendingImages, faces: qqPendingFaces },
    });
    $("#qqChatText").value = "";
    qqPendingImages = [];
    qqPendingFaces = [];
    updateQqPendingHint();
    await loadQqHistory(false);
  } catch (e) {
    toast("发送失败：" + e.message, true);
  } finally {
    btn.disabled = false;
  }
}

$("#btnQqChatSend").addEventListener("click", sendQqMessage);
$("#qqChatText").addEventListener("keydown", (e) => {
  if (e.key === "Enter") sendQqMessage();
});

$("#btnQqAdminRefresh").addEventListener("click", () => {
  loadQqAdmin().catch((e) => toast("刷新失败：" + e.message, true));
});
