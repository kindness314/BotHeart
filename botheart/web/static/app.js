"use strict";

/* BotHeart 管理面板前端 —— 原生 JS + fetch，无构建、无外部 CDN */

document.documentElement.classList.add("js");

const TOKEN_KEY = "botheart_admin_token";
let token = localStorage.getItem(TOKEN_KEY) || "";
let tokenFromStorage = Boolean(token);

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

const modalLayers = [];
const modalBackground = () => $$("header.topbar, .news, #guardrailBanner, #viewport, .pager");

function openModalLayer(modal, focus) {
  if (!modal.classList.contains("hidden")) return;
  const background = modalLayers.length ? [modalLayers.at(-1).modal] : modalBackground();
  modalLayers.push({ modal, previous: document.activeElement, background });
  for (const el of background) el.inert = true;
  modal.classList.remove("hidden");
  focus.focus({ preventScroll: true });
}

function closeModalLayer(modal) {
  if (modalLayers.at(-1)?.modal !== modal) return;
  const { previous, background } = modalLayers.pop();
  modal.classList.add("hidden");
  for (const el of background) el.inert = false;
  if (previous?.isConnected) previous.focus({ preventScroll: true });
}

/* 统一无障碍确认 / 输入弹窗（替代原生 window.confirm / window.prompt） */
let dialogResolver = null;

function openDialog({ title = "请确认", message = "", okText = "确认", cancelText = "取消", promptMode = false, defaultValue = "", placeholder = "" } = {}) {
  const modal = $("#dialogModal");
  if (!modal) {
    return Promise.resolve(promptMode ? null : false);
  }
  if (dialogResolver) {
    const prev = dialogResolver;
    dialogResolver = null;
    prev(promptMode ? null : false);
  }
  $("#dialogHeading").textContent = title;
  $("#dialogMessage").textContent = message;
  const input = $("#dialogInput");
  const okBtn = $("#btnDialogOk");
  const cancelBtn = $("#btnDialogCancel");
  okBtn.textContent = okText;
  cancelBtn.textContent = cancelText;
  input.classList.toggle("hidden", !promptMode);
  input.value = defaultValue || "";
  input.placeholder = placeholder || "";
  return new Promise((resolve) => {
    const finish = (value) => {
      if (!dialogResolver) return;
      dialogResolver = null;
      okBtn.onclick = null;
      cancelBtn.onclick = null;
      modal.onclick = null;
      input.onkeydown = null;
      modal.onkeydown = null;
      closeModalLayer(modal);
      resolve(value);
    };
    dialogResolver = finish;
    okBtn.onclick = () => finish(promptMode ? input.value : true);
    cancelBtn.onclick = () => finish(promptMode ? null : false);
    modal.onclick = (e) => {
      if (e.target === modal) finish(promptMode ? null : false);
    };
    modal.onkeydown = (e) => {
      if (e.key === "Escape") {
        e.preventDefault();
        finish(promptMode ? null : false);
      }
    };
    input.onkeydown = (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        finish(input.value);
      }
    };
    openModalLayer(modal, promptMode ? input : okBtn);
  });
}

function uiConfirm(message, opts = {}) {
  return openDialog(Object.assign({ title: "请确认", message, promptMode: false }, opts));
}

function uiPrompt(message, opts = {}) {
  return openDialog(Object.assign({ title: "请输入", message, promptMode: true }, opts));
}

/* ---------------- 通用工具 ---------------- */

async function api(path, options = {}, { background = false, timeoutMs = (options.method && options.method !== "GET" ? 120000 : 20000) } = {}) {
  const headers = Object.assign({}, options.headers || {});
  if (token) headers["Authorization"] = "Bearer " + token;
  if (options.body !== undefined && !(options.body instanceof FormData)) {
    headers["Content-Type"] = "application/json";
    options = Object.assign({}, options, { body: JSON.stringify(options.body) });
  }
  const timeout = timeoutMs > 0 ? AbortSignal.timeout(timeoutMs) : null;
  const activeSignal = timeout && options.signal ? AbortSignal.any([options.signal, timeout]) : options.signal || timeout;
  try {
    const resp = await fetch(path, Object.assign({}, options, { headers, signal: activeSignal }));
    if (resp.status === 401) {
      if (!background && !activeSignal?.aborted) showLogin();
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

function startPoller({ fn, intervalMs, deadlineMs, onTimeout, onUnauthorized, immediate = false }) {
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

function toast(msg, isError = false) {
  const el = $("#toast");
  el.textContent = msg;
  const announcement = $(isError ? "#toastAlert" : "#toastStatus");
  $(isError ? "#toastStatus" : "#toastAlert").textContent = "";
  announcement.replaceChildren(document.createTextNode(msg));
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
  else if ("value" in el && (el.tagName === "INPUT" || el.tagName === "TEXTAREA" || el.tagName === "SELECT")) {
    el.value = v == null ? "" : String(v);
  } else {
    el.textContent = v == null || v === "" ? "—" : String(v);
  }
}

function splitList(s) {
  return String(s || "").split(/[，,]/).map((x) => x.trim()).filter(Boolean);
}

/* ---------------- 开场 / 时钟 / 光环 / 报错条 / 数字滚动（demo 移植） ---------------- */

const motionPreference = window.matchMedia?.("(prefers-reduced-motion: reduce)");
const REDUCE = Boolean(motionPreference?.matches);

/* 运行时可变的动态偏好：用户在系统里切换后无需刷新 */
function reduceMotion() {
  return Boolean(motionPreference?.matches);
}

/* 首屏直达（已退役 960ms 假进度启动遮罩） */
(function boot() {
  countUp();
  revealSeen($("#page-status"));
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
    const target = Number(el.dataset.count);
    if (reduceMotion()) {
      el.textContent = target.toLocaleString();
      return;
    }
    const t0 = performance.now(), DUR = 700;
    (function tick(t) {
      const p = Math.min(1, (t - t0) / DUR), e = 1 - Math.pow(1 - p, 3);
      el.textContent = Math.floor(target * e).toLocaleString();
      if (p < 1 && !reduceMotion()) requestAnimationFrame(tick);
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

function statusCount(value) {
  if (typeof value !== "number" && (typeof value !== "string" || !value.trim())) return null;
  const count = Number(value);
  return Number.isFinite(count) && count >= 0 ? count : null;
}

function statusCountHtml(value) {
  const count = statusCount(value);
  return count === null ? "<b>—</b>" : "<b data-count='" + count + "'>0</b>";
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
  setMetric("metricTokens", "Token " + (buckets.length ? compactNumber(total.tokens) : "—"));
  setMetric("metricModelRate", "模型成功率 " + successRate(total));
  const sandbox = (services.sandbox && services.sandbox.usage) || {};
  setMetric("metricSandboxRate", "沙盒成功率 " + successRate(sandbox, true));
  setMetric("metricSandboxCalls", "沙盒调用 " + (statusCount(sandbox.calls) ?? "—"));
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

/* 时钟（rAF：跳秒 tick + 进度条 + 日期；切后台立即挂起避免空转） */
(function clock() {
  const h = $("#c-h"), m = $("#c-m"), s = $("#c-s"), bar = $("#cbar"), date = $("#cdate"), tEl = $("#clock");
  if (!h || !m || !s || !bar || !date) return;
  let lastSecond = -1;
  let rafId = 0;
  let timerId = 0;
  const z = (n) => (n < 10 ? "0" : "") + n;
  function stopClock() {
    if (rafId) { cancelAnimationFrame(rafId); rafId = 0; }
    if (timerId) { clearTimeout(timerId); timerId = 0; }
  }
  function tick() {
    if (document.hidden) { stopClock(); return; }
    const d = new Date();
    const reduced = reduceMotion();
    const second = Math.floor(d.getTime() / 1000);
    if (second !== lastSecond) {
      lastSecond = second;
      h.textContent = z(d.getHours());
      m.textContent = z(d.getMinutes());
      s.textContent = z(d.getSeconds());
      date.textContent = d.getFullYear() + "-" + z(d.getMonth() + 1) + "-" + z(d.getDate()) + " " + "日一二三四五六"[d.getDay()];
      if (!reduced && tEl) {
        tEl.classList.add("tick");
        setTimeout(() => tEl.classList.remove("tick"), 90);
      }
    }
    if (reduced) {
      timerId = setTimeout(tick, 1000 - d.getMilliseconds());
    } else {
      bar.style.width = ((d.getSeconds() + d.getMilliseconds() / 1000) / 60) * 100 + "%";
      rafId = requestAnimationFrame(tick);
    }
  }
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) stopClock();
    else tick();
  });
  motionPreference?.addEventListener?.("change", () => {
    stopClock();
    if (!document.hidden) tick();
  });
  if (!document.hidden) tick();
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
      if (card && !card.closest("#page-guardrails")) {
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

const TAB_ORDER = ["status", "sandbox", "logs", "chat", "history", "tasks", "memories", "persons", "reading", "settings", "persona", "qq", "qqadmin", "plugins", "guardrails", "approvals", "features"];
/* 顶栏 5 组页签 ↔ 17 屏的映射（组内子页由 subbar 切换）
   阅读归入「记忆」组：它产出的是长期知识（作品/观点/候选），和记忆库、人物一样
   属于「关于人与世界已知什么」，而不是运行设置；功能中心独立为第 5 组一级页。 */
const GROUP_PAGES = [
  ["status", "sandbox", "logs"],
  ["chat", "history", "tasks"],
  ["memories", "persons", "reading"],
  ["settings", "persona", "qq", "qqadmin", "plugins", "guardrails", "approvals"],
  ["features"],
];
const PAGE_LABELS = { status: "运行状态", sandbox: "沙盒", settings: "设置", persona: "人设", memories: "记忆库", persons: "人物", reading: "阅读", plugins: "插件", guardrails: "禁令", approvals: "审批", qq: "QQ 接入", qqadmin: "QQ 管理", chat: "测试对话", history: "会话", tasks: "任务", logs: "日志", features: "功能中心" };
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
let logPoller = null;
let qrcodeLoginPoller = null;
let qrcodeRefreshPoller = null;
let qrcodeRequest = null;
let historyListSeq = 0;
const dirtyPages = new Set();
const savingPages = new Set();
let activeIdx = 0;
let sandboxSettingsLoaded = false;
let sandboxRefreshing = false;
let sandboxSaving = false;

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
      "<button type='button' class='sub" + (k === TAB_ORDER[idx] ? " on' aria-current='page" : "") + "' data-page='" + k + "'>" + (PAGE_LABELS[k] || k) + "</button>"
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
  sandbox: loadSandbox,
  settings: loadSettings,
  persona: loadPersonaPage,
  memories: loadMemories,
  persons: loadPersons,
  reading: loadReading,
  plugins: loadPlugins,
  guardrails: loadGuardrails,
  approvals: loadApprovals,
  chat: async () => {},
  history: loadHistory,
  tasks: loadTasks,
  qq: loadQQ,
  qqadmin: loadQqAdmin,
  logs: loadLogs,
};

function warnAboutDrafts(event) {
  event.preventDefault();
  event.returnValue = true;
}

function setDraftDirty(page, dirty) {
  if (dirty) {
    dirtyPages.add(page);
  } else {
    dirtyPages.delete(page);
  }
  $("#" + page + "DirtyHint").classList.toggle("hidden", !dirty);
  if (dirtyPages.size) window.addEventListener("beforeunload", warnAboutDrafts);
  else window.removeEventListener("beforeunload", warnAboutDrafts);
}

function setDraftSaving(page, saving) {
  if (saving) savingPages.add(page);
  else savingPages.delete(page);
  $("#" + page + "DirtyHint button").disabled = saving;
}

function watchDraft(page, root, fields, reload) {
  for (const type of ["input", "change"]) {
    $(root).addEventListener(type, (e) => {
      if (e.target.matches(fields) && !e.target.disabled) setDraftDirty(page, true);
    });
  }
  $("#" + page + "DirtyHint button").addEventListener("click", () => {
    if (savingPages.has(page)) return;
    setDraftDirty(page, false);
    reload();
  });
}

function activatePage(key) {
  if (key === "logs") refreshLogTimer();
  else stopLogPolling();
  if (key !== "qq" && stopQrcodePolling()) {
    if (!$("#qrcodeContainer img")) $("#qrcodeContainer").textContent = "点击「获取二维码」";
    $("#qrcodeStatus").textContent = "已停止检查扫码状态，请重新获取二维码";
  }
  if (key === "settings" && dirtyPages.has(key)) return;
  const loader = TAB_LOADERS[key];
  if (loader) loader().catch((e) => toast("加载失败：" + e.message, true));
}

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
  isBlocked: () => modalLayers.length > 0,
  onActivate(key, index, source) {
    currentTab = key;
    activeIdx = index;
    renderSubbar(index);
    if (window.BHStory) window.BHStory.update({ scene: ["status", "session", "memory", "config", "status"][groupOf(index)], page: TAB_ORDER[index] });
    revealSeen(document.getElementById("page-" + key));
    activatePage(key);
    try {
      document.dispatchEvent(new CustomEvent("bh:tabactivate", { detail: { key, index, source } }));
    } catch (_) {}
  },
});

/* 首屏叙事事实：直接读取六层聚合 /api/story（历史与人物页按需在切换时加载，避免首屏重复请求）。 */
async function primeStoryFacts() {
  try {
    await loadStoryFacts();
  } catch (e) {
    console.warn("[BHStory] 六层聚合事实加载失败", e);
    syncStory();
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
    activatePage(name);
    try {
      document.dispatchEvent(new CustomEvent("bh:tabactivate", { detail: { key: name, index: i, source: "same-tab" } }));
    } catch (_) {}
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
  if (st.guardrails) renderGuardrailBanner(st.guardrails);
  else refreshGuardrailBanner();
  const s = st.services || {};
  const badge = $("#connStatus");
  if (badge) {
    badge.textContent = "已连接";
    badge.classList.remove("error");
  }
  const cards = [
    {
      name: "大模型",
      state: s.llm?.mock ? "bad" : "ok",
      stat: (s.llm && s.llm.model) || "-",
      foot: (s.llm && s.llm.mock ? "演示模式（mock）" : "真实调用") + " · " + ((s.llm && s.llm.base_url) || "-"),
    },
    {
      name: "QQ 接入",
      state: s.napcat?.connected ? "ok" : "bad",
      stat: s.napcat && s.napcat.connected ? "在线" : "离线",
      foot: "NapCat · " + ((s.napcat && s.napcat.ws_url) || "-"),
    },
    {
      name: "向量记忆",
      state: s.qdrant?.available ? "ok" : "bad",
      stat: s.qdrant && s.qdrant.available ? "可用" : "降级",
      foot: s.qdrant && s.qdrant.available ? "Qdrant 已连接" : "纯 SQLite 兜底",
    },
    {
      name: "代码沙箱",
      state: s.sandbox?.enabled === false ? "off" : s.sandbox?.available ? "ok" : "bad",
      stat: s.sandbox?.enabled === false ? "关闭" : s.sandbox?.available ? "就绪" : "不可用",
      foot: "开关 " + (s.sandbox?.enabled == null ? "—" : s.sandbox.enabled ? "ON" : "OFF") + " · 隔离执行",
    },
  ];
  const stateLabels = { ok: "● 正常", off: "○ 未启用", bad: "○ 异常" };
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
      "<span class='state " + c.state + "'>" + stateLabels[c.state] + "</span>" +
      "</div>" +
      "<div class='name'>" + esc(c.name) + "</div>" +
      "<div class='stat'>" + esc(c.stat) + "</div>" +
      "<div class='foot'>" + esc(c.foot) + "</div>" +
      "</div>";
    grid.appendChild(card);
  });
  const d = st.data || {};
  storyFacts.machineReady = true;
  const memories = statusCount(d.memories);
  if (memories !== null) {
    storyFacts.memoryCount = Math.floor(memories);
  }
  syncStory();
  const enabledCards = cards.filter((c) => c.state !== "off");
  const badCards = enabledCards.filter((c) => c.state === "bad");
  const allOk = badCards.length === 0;
  setBasicHealth(allOk);
  renderUsageMetrics(st);
  $("#shState").textContent = allOk ? "全部正常" : (enabledCards.length - badCards.length) + "/" + enabledCards.length + " 服务正常";
  const dot = document.querySelector(".sh-state .dot");
  if (dot) {
    dot.classList.remove("ok", "bad");
    dot.classList.add(allOk ? "ok" : "bad");
  }
  $("#shLine").textContent = allOk ? "已启用的服务正常。" : badCards.map((c) => c.name).join("、") + " 异常。";
  $("#shSub").textContent = "最近同步 " + new Date().toLocaleTimeString("zh-CN", { hour12: false });
  const counts = [[d.memories, "记忆条目"], [d.archived_messages, "已归档消息"], [d.db_size_mb, "库体 MB"]];
  const renderCount = ([value, label], className) =>
    "<div class='" + className + "'>" + statusCountHtml(value) + "<span>" + label + "</span></div>";
  $("#shKpis").innerHTML = counts.slice(0, 2).map((item) => renderCount(item, "kpi")).join("") +
    "<div class='kpi'><b>" + esc(st.version || "-") + "</b><span>版本</span></div>" + renderCount(counts[2], "kpi");
  $("#statusUsage").innerHTML = counts.map((item) => renderCount(item, "u rv")).join("");
  $("#statusExtra").innerHTML =
    "<h3>概览</h3><p>版本 <code>" + esc(st.version || "-") +
    "</code> ｜ 当前人设：" + esc(st.persona_name || "（未设置）") + "</p>" +
    "<p>数据库 <code>" + (statusCount(d.db_size_mb) ?? "—") + " MB</code> ｜ 记忆 <code>" +
    (memories ?? "—") + "</code> 条 ｜ 已归档消息 <code>" + (statusCount(d.archived_messages) ?? "—") + "</code> 条</p>";
  $("#resPersona").textContent = st.persona_name || "-";
  $("#resMemories").textContent = memories ?? "—";
  countUp();
  revealSeen($("#page-status"));

}
$("#btnRefreshStatus").addEventListener("click", () => {
  loadStatus();
});

/* 导出数据备份：带鉴权下载 JSON 并校验完整标记 */
$("#btnExport").addEventListener("click", async () => {
  try {
    const r = await fetch("/api/export", { headers: token ? { Authorization: "Bearer " + token } : {} });
    if (r.status === 401) { showLogin(); throw new Error("请先登录管理面板"); }
    if (!r.ok) throw new Error("导出失败（HTTP " + r.status + "）");
    const text = await r.text();
    let parsed;
    try { parsed = JSON.parse(text); } catch { throw new Error("导出流不完整或 JSON 已截断"); }
    if (!parsed || parsed.complete !== true) throw new Error("导出数据未包含完整结束标记");
    const blob = new Blob([text], { type: "application/json" });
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

/* ---------------- 禁令页 ---------------- */
let guardrailSnapshot = null;
let guardrailProValue = null;
let guardrailReadEpoch = 0;

function guardrailReadReason(error) {
  return error.status === 404 ? "服务器尚未启用禁令系统" : "禁令状态读取失败：" + reasonOf(error);
}

function renderGuardrailBanner(snapshot) {
  const banner = $("#guardrailBanner");
  banner.classList.toggle("hidden", !snapshot.paused);
  banner.textContent = snapshot.paused ? "对外 API 已暂停，请到禁令页处理" : "";
}

function renderGuardrailReadError(error) {
  const banner = $("#guardrailBanner");
  banner.classList.remove("hidden");
  banner.textContent = guardrailReadReason(error);
}

async function refreshGuardrailBanner() {
  try { renderGuardrailBanner(await api("/api/guardrails")); }
  catch (error) { renderGuardrailReadError(error); }
}

function setGuardrailFeedback(text, error = false) {
  const el = $("#guardrailFeedback");
  el.textContent = text;
  el.classList.toggle("error-state", error);
}

function guardrailAmount(incident) {
  const basis = { provider_reported: "供应商报告费用", provider_allowance: "套餐额度折合", estimated_upper_bound: "高峰价格上界估算", calculated: "计算费用" };
  return incident.cost_cny == null ? "金额未知" : (basis[incident.basis] || "计算费用") + " ¥" + incident.cost_cny;
}

function guardrailIncidentReason(incident) {
  const reasons = { over_threshold: "单次费用超限", unknown_usage: "费用依据不足", storage_failure: "禁令存储不可用", interrupted_requests: "请求中断，费用待核查" };
  return reasons[incident.reason] || incident.detail || "费用异常待核查";
}

function renderGuardrails(snapshot) {
  if (typeof snapshot.cost_enabled !== "boolean") throw new Error("服务器未返回费用禁令开关状态");
  guardrailSnapshot = snapshot;
  if (guardrailProValue !== null) snapshot.block_pro = guardrailProValue;
  renderGuardrailBanner(snapshot);
  $("#guardrailCostEnabled").checked = snapshot.cost_enabled;
  $("#guardrailCostEnabled").indeterminate = false;
  $("#guardrailCostEnabled").disabled = false;
  $("#guardrailState").textContent = snapshot.paused ? "已暂停" : !snapshot.cost_enabled ? "已关闭" : (snapshot.prices || []).length ? "运行中" : "未配置价格";
  const readWarning = $("#guardrailReadError");
  readWarning.textContent = snapshot.storage_warning || "";
  readWarning.classList.toggle("hidden", !snapshot.storage_warning);
  const incident = snapshot.incident;
  $("#guardrailIncident").classList.toggle("hidden", !incident);
  $("#guardrailIncident").textContent = incident ? guardrailAmount(incident) + " · " + guardrailIncidentReason(incident) : "";
  const editor = $("#guardrailPrices"), saved = JSON.stringify(snapshot.prices || [], null, 2);
  if (editor.dataset.saved === undefined || editor.value === editor.dataset.saved) editor.value = saved;
  editor.dataset.saved = saved;
  for (const id of ["#guardrailPrices", "#btnGuardrailPricesSave"]) $(id).disabled = false;
  const canResume = Boolean(snapshot.paused && incident && incident.id);
  $("#guardrailRecovery").classList.toggle("hidden", !snapshot.paused);
  $("#guardrailResumeNote").disabled = !canResume;
  $("#btnGuardrailResume").disabled = !canResume;
  const audit = $("#guardrailAudit");
  audit.replaceChildren();
  for (const entry of snapshot.incidents || []) {
    const li = document.createElement("li");
    const details = document.createElement("details");
    const summary = document.createElement("summary");
    const date = new Date(entry.created_at);
    const time = Number.isNaN(date.getTime()) ? "时间未知" : date.toLocaleString("zh-CN", { hour12: false });
    summary.textContent = time + " · " + (entry.model || "模型未记录") + " · " + guardrailAmount(entry) + " · " + (entry.resumed_at ? "已恢复" : "待处理");
    details.appendChild(summary);
    if (entry.resume_note) {
      const note = document.createElement("p");
      note.textContent = "恢复说明：" + entry.resume_note;
      details.appendChild(note);
    }
    const pre = document.createElement("pre");
    pre.className = "guardrail-detail";
    pre.textContent = JSON.stringify(entry, null, 2);
    details.appendChild(pre);
    li.appendChild(details);
    audit.appendChild(li);
  }
  if (!audit.children.length) {
    const li = document.createElement("li");
    li.textContent = "暂无处理记录";
    audit.appendChild(li);
  }
  renderModelList();
}

async function loadGuardrailPro(epoch) {
  guardrailProValue = null;
  $("#guardrailProState").textContent = "未知";
  $("#guardrailBlockPro").indeterminate = true;
  $("#guardrailBlockPro").disabled = true;
  $("#guardrailProError").classList.add("hidden");
  try {
    const settings = await api("/api/settings");
    if (epoch !== guardrailReadEpoch) return;
    if (typeof settings.llm_block_pro !== "boolean") throw new Error("服务器未返回 pro 禁令状态");
    guardrailProValue = settings.llm_block_pro;
    $("#guardrailProState").textContent = guardrailProValue ? "已启用" : "已关闭";
    $("#guardrailBlockPro").checked = guardrailProValue;
    $("#guardrailBlockPro").indeterminate = false;
    $("#guardrailBlockPro").disabled = false;
    if (guardrailSnapshot) guardrailSnapshot.block_pro = guardrailProValue;
    if (settingsSnapshot) settingsSnapshot.llm_block_pro = guardrailProValue;
    renderModelList();
  } catch (error) {
    if (epoch !== guardrailReadEpoch) return;
    $("#guardrailProError").textContent = "读取失败：" + reasonOf(error);
    $("#guardrailProError").classList.remove("hidden");
  }
}

async function loadGuardrailCost(epoch) {
  guardrailSnapshot = null;
  $("#guardrailState").textContent = "读取中…";
  $("#guardrailCostEnabled").disabled = true;
  $("#guardrailCostEnabled").indeterminate = true;
  $("#guardrailReadError").classList.add("hidden");
  $("#guardrailIncident").classList.add("hidden");
  $("#guardrailRecovery").classList.add("hidden");
  for (const id of ["#guardrailPrices", "#btnGuardrailPricesSave", "#guardrailResumeNote", "#btnGuardrailResume"]) $(id).disabled = true;
  $("#guardrailAudit").textContent = "读取中…";
  try {
    const snapshot = await api("/api/guardrails");
    if (epoch === guardrailReadEpoch) renderGuardrails(snapshot);
  } catch (error) {
    if (epoch !== guardrailReadEpoch) return;
    $("#guardrailState").textContent = "读取失败";
    $("#guardrailReadError").textContent = guardrailReadReason(error);
    $("#guardrailReadError").classList.remove("hidden");
    $("#guardrailAudit").textContent = "处理记录读取失败";
    renderGuardrailReadError(error);
  }
}

async function loadGuardrails() {
  const epoch = ++guardrailReadEpoch;
  setGuardrailFeedback("");
  await Promise.all([loadGuardrailPro(epoch), loadGuardrailCost(epoch)]);
}

async function guardrailAction(button, action, success) {
  const pro = button.id === "guardrailBlockPro";
  button.disabled = true;
  setGuardrailFeedback("正在保存…");
  try {
    await action();
    if (pro) await loadGuardrailPro(guardrailReadEpoch);
    else await loadGuardrailCost(guardrailReadEpoch);
    if (pro ? guardrailProValue !== null : guardrailSnapshot) setGuardrailFeedback(success);
    else setGuardrailFeedback("操作已提交，状态读取失败，请刷新核查", true);
  } catch (error) {
    if (pro) button.checked = guardrailProValue;
    if (button.id === "guardrailCostEnabled" && guardrailSnapshot) button.checked = guardrailSnapshot.cost_enabled;
    setGuardrailFeedback(reasonOf(error), true);
  }
  finally {
    button.disabled = pro ? guardrailProValue === null : !guardrailSnapshot || (button.id === "btnGuardrailResume" && !(guardrailSnapshot.paused && guardrailSnapshot.incident?.id));
  }
}

$("#btnGuardrailsRefresh").addEventListener("click", () => loadGuardrails());
$("#guardrailBlockPro").addEventListener("change", (e) => guardrailAction(e.currentTarget,
  () => api("/api/settings", { method: "PUT", body: { llm_block_pro: e.currentTarget.checked } }), "pro 禁令已保存"));
$("#guardrailCostEnabled").addEventListener("change", (e) => guardrailAction(e.currentTarget,
  () => api("/api/guardrails/cost", { method: "PUT", body: { enabled: e.currentTarget.checked } }), "费用禁令已保存"));
$("#btnGuardrailPricesSave").addEventListener("click", (e) => guardrailAction(e.currentTarget, async () => {
  let prices;
  try { prices = JSON.parse($("#guardrailPrices").value); }
  catch (err) { throw new Error("价格 JSON 无法解析：" + err.message); }
  if (!Array.isArray(prices)) throw new Error("价格 JSON 必须是数组");
  await api("/api/guardrails/prices", { method: "PUT", body: { prices } });
  $("#guardrailPrices").dataset.saved = JSON.stringify(prices, null, 2);
}, "价格已保存"));
$("#btnGuardrailPricesPreview").addEventListener("click", async (e) => {
  const button = e.currentTarget;
  button.disabled = true;
  setGuardrailFeedback("正在读取官方报价…");
  try {
    const editor = $("#guardrailPrices"), draft = editor.value;
    let local;
    try { local = JSON.parse(draft); }
    catch (error) { throw new Error("请先修正价格 JSON，官方报价读取会保留你的草稿"); }
    if (!Array.isArray(local)) throw new Error("价格 JSON 必须是数组");
    const result = await api("/api/guardrails/prices/preview", { method: "POST", body: { usd_cny: $("#guardrailUsdCny").value.trim() || null } });
    if (result.imported > 0 && editor.value === draft) {
      const key = p => JSON.stringify([p.provider, p.model, p.operation || "chat"]);
      const imported = new Set(result.imported_keys.map(k => JSON.stringify(k)));
      editor.value = JSON.stringify(local.filter(p => !imported.has(key(p))).concat(result.prices.filter(p => imported.has(key(p)))), null, 2);
    }
    setGuardrailFeedback("读取 " + result.imported + " 项报价，核对后保存。" + (result.warnings || []).join("；"), result.imported === 0);
  } catch (error) { setGuardrailFeedback(reasonOf(error), true); }
  finally { button.disabled = false; }
});
$("#btnGuardrailResume").addEventListener("click", (e) => {
  const incident = guardrailSnapshot && guardrailSnapshot.incident;
  const note = $("#guardrailResumeNote").value.trim();
  if (!incident || !guardrailSnapshot.paused) return;
  if (!note) { setGuardrailFeedback("请填写恢复说明", true); $("#guardrailResumeNote").focus(); return; }
  guardrailAction(e.currentTarget, async () => {
    await api("/api/guardrails/resume", { method: "POST", body: { incident_id: incident.id, note } });
    $("#guardrailResumeNote").value = "";
  }, "已人工恢复，不会重放请求；pro 禁令保持原规则");
});

/* ---------------- 沙盒页 ---------------- */


function syncSandboxControls() {
  $("#btnSandboxRefresh").disabled = sandboxRefreshing || sandboxSaving;
  $("#btnSandboxSave").disabled = !sandboxSettingsLoaded || sandboxRefreshing || sandboxSaving;
  $$("#sandboxSettingsFields input, #sandboxSettingsFields select").forEach((el) => {
    el.disabled = !sandboxSettingsLoaded || sandboxRefreshing || sandboxSaving;
  });
}

function sandboxFeedback(id, text, error = false) {
  const el = $("#" + id);
  el.textContent = text;
  el.classList.toggle("error-state", error);
}

function renderSandboxRuntime(sandbox) {
  if (!sandbox || typeof sandbox !== "object") {
    $("#sandboxRuntime").innerHTML = "<p class='hint'>运行状态未知：接口未提供沙盒状态。</p>";
    return;
  }
  const flag = (value, yes, no) => value === true ? yes : value === false ? no : "未知";
  const usage = sandbox.usage || {};
  const count = (value) => typeof value === "number" && Number.isFinite(value) && value >= 0;
  const callsKnown = count(usage.calls);
  const errorsKnown = count(usage.errors);
  const rate = !callsKnown ? "未知" : usage.calls === 0 ? "无调用" :
    !errorsKnown || usage.errors > usage.calls ? "未知" : successRate(usage, true);
  const rows = [
    ["启用状态", flag(sandbox.enabled, "已启用", "未启用")],
    ["可用状态", flag(sandbox.available, "可用", "不可用")],
    ["当前运行后端", sandbox.backend || "未知"],
    ["不可用原因", sandbox.unavailable_reason || (sandbox.available === true ? "无" : "未提供")],
    ["累计调用", callsKnown ? usage.calls : "未知"],
    ["累计失败", errorsKnown ? usage.errors : "未知"],
    ["成功率", rate],
  ];
  $("#sandboxRuntime").innerHTML = "<div class='grid-2'>" + rows.map(([label, value]) =>
    "<div><span class='hint'>" + esc(label) + "</span><p>" + esc(value) + "</p></div>"
  ).join("") + "</div>";
}

async function loadSandboxStatus() {
  sandboxFeedback("sandboxStatusFeedback", "正在读取运行状态…");
  $("#sandboxRuntime").innerHTML = "<p class='hint'>运行状态未知，正在读取。</p>";
  try {
    const status = await api("/api/status");
    const sandbox = status && status.services && status.services.sandbox;
    renderSandboxRuntime(sandbox);
    sandboxFeedback("sandboxStatusFeedback", sandbox ? "运行状态已更新。" : "沙盒状态未知，可点击刷新重试。", !sandbox);
  } catch (error) {
    $("#sandboxRuntime").innerHTML = "<p class='hint'>运行状态、用量和成功率未知。</p>";
    sandboxFeedback("sandboxStatusFeedback", "运行状态" + readFailed(reasonOf(error)) + " 点击刷新重试。", true);
  }
}

function applySandboxSettings(settings) {
  if (!settings || !["docker", "gvisor"].includes(settings.sandbox_backend) ||
      !Number.isInteger(settings.sandbox_exec_timeout) || settings.sandbox_exec_timeout < 1 || settings.sandbox_exec_timeout > 1800) {
    throw new Error("沙盒设置不完整或无效");
  }
  setVal("setSandboxBackend", settings.sandbox_backend);
  setVal("setSandboxExecTimeout", settings.sandbox_exec_timeout);
  sandboxSettingsLoaded = true;
}

async function loadSandboxSettings() {
  sandboxSettingsLoaded = false;
  sandboxFeedback("sandboxSettingsFeedback", "正在读取沙盒设置…");
  try {
    applySandboxSettings(await api("/api/settings"));
    sandboxFeedback("sandboxSettingsFeedback", "沙盒设置已读取；配置后端与当前运行后端可能不同，切换需重启。");
  } catch (error) {
    sandboxFeedback("sandboxSettingsFeedback", "沙盒设置" + readFailed(reasonOf(error)) + " 点击刷新重试，读取成功前不可保存。", true);
  }
}

async function loadSandbox() {
  if (sandboxRefreshing || sandboxSaving) return;
  sandboxRefreshing = true;
  syncSandboxControls();
  try {
    await Promise.all([loadSandboxStatus(), loadSandboxSettings()]);
  } finally {
    sandboxRefreshing = false;
    syncSandboxControls();
  }
}

async function saveSandboxSettings() {
  if (!sandboxSettingsLoaded || sandboxRefreshing || sandboxSaving) return;
  const timeout = $("#setSandboxExecTimeout");
  if (!timeout.reportValidity()) return;
  const body = {
    sandbox_backend: $("#setSandboxBackend").value,
    sandbox_exec_timeout: Number(timeout.value),
  };
  sandboxSaving = true;
  syncSandboxControls();
  sandboxFeedback("sandboxSettingsFeedback", "正在保存沙盒设置…");
  try {
    applySandboxSettings(await api("/api/settings", { method: "PUT", body }));
    sandboxFeedback("sandboxSettingsFeedback", "沙盒设置已保存。后端切换需重启；当前运行后端以上方运行状态为准。");
  } catch (error) {
    sandboxFeedback("sandboxSettingsFeedback", "保存失败：" + reasonOf(error) + "。可重试保存。", true);
  } finally {
    sandboxSaving = false;
    syncSandboxControls();
  }
}

$("#btnSandboxRefresh").addEventListener("click", loadSandbox);
$("#btnSandboxSave").addEventListener("click", saveSandboxSettings);

/* ---------------- 设置页 ---------------- */

const SET_FIELD_IDS = {
  llm_base_url: "setLlmBaseUrl",
  llm_api_key: "setLlmApiKey",
  llm_chat_model: "setLlmChatModel",
  llm_think_model: "setLlmThinkModel",
  llm_embed_model: "setLlmEmbedModel",
  llm_mock: "setLlmMock",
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
  // 阅读（读书所得形成的人格倾向）
  reading_enabled: "setReadingEnabled",
  // 主动对话
  initiator_channel_cooldown_s: "setInitiatorCooldown",
};

let settingsSnapshot = null;
let settingsReady = false;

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
  const blockPro = guardrailSnapshot ? guardrailSnapshot.block_pro : settingsSnapshot?.llm_block_pro !== false;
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
  const blockPro = guardrailSnapshot ? guardrailSnapshot.block_pro : settingsSnapshot?.llm_block_pro !== false;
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
  if (!settingsReady) return;
  const rawName = await uiPrompt("档案名称（同名覆盖；Key 显示为 sk-*** 时保留该档案原 Key）：", { title: "保存配置档案", placeholder: "如：DeepSeek 主力" });
  const name = (rawName || "").trim();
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
  if (!settingsReady || savingPages.has("settings")) return;
  const name = $("#llmProfileSelect").value;
  if (!name) {
    toast("先在下拉框选择一个档案", true);
    return;
  }
  if (dirtyPages.has("settings") && !await uiConfirm("切换档案会放弃未保存的设置，是否继续？", { title: "切换配置档案" })) return;
  setDraftSaving("settings", true);
  setSettingsReady(false);
  try {
    await api("/api/llm_profiles/" + encodeURIComponent(name) + "/apply", { method: "POST" });
  } catch (e) {
    toast("切换失败：" + e.message, true);
    return;
  } finally {
    setDraftSaving("settings", false);
    setSettingsReady(true);
  }
  setDraftDirty("settings", false);
  toast("已切换到档案「" + name + "」，即时生效");
  await loadSettings();
});

$("#btnProfileDelete").addEventListener("click", async () => {
  const name = $("#llmProfileSelect").value;
  if (!name) {
    toast("先在下拉框选择一个档案", true);
    return;
  }
  if (!await uiConfirm("删除档案「" + name + "」？（不影响当前生效的配置）", { title: "删除配置档案", okText: "删除" })) return;
  try {
    await api("/api/llm_profiles/" + encodeURIComponent(name), { method: "DELETE" });
    toast("档案已删除");
    await loadLlmProfiles();
  } catch (e) {
    toast("删除失败：" + e.message, true);
  }
});

const settingsFields = ["#setLlmProvider", ...Object.values(SET_FIELD_IDS).map((id) => "#" + id)].join(",");
let settingsLoadSeq = 0;

function setSettingsReady(ready) {
  settingsReady = ready;
  setSettingsEditable(ready);
}

function setSettingsEditable(editable) {
  $$(settingsFields + ",#btnSettingsSave,#btnProfileSave,#btnProfileApply").forEach((el) => { el.disabled = !editable; });
}

function renderSettingsForm(s) {
  settingsSnapshot = s;
  renderModelList();
  for (const key in SET_FIELD_IDS) setVal(SET_FIELD_IDS[key], s[key]);
  // 按当前 base_url 自动选中供应商（匹配不到保持「自定义」）
  const matched = LLM_PROVIDERS.find((p) => p.base_url === s.llm_base_url);
  setVal("setLlmProvider", matched ? matched.id : "");
}

async function loadSettings() {
  if (dirtyPages.has("settings") || savingPages.has("settings")) return;
  const seq = ++settingsLoadSeq;
  const status = $("#settingsLoadStatus");
  setSettingsReady(false);
  status.textContent = "正在读取设置…";
  let s;
  try {
    s = await api("/api/settings");
    if (seq !== settingsLoadSeq) return;
    renderSettingsForm(s);
  } catch (e) {
    if (seq === settingsLoadSeq) status.innerHTML = readErrorHtml(reasonOf(e));
    return;
  }
  status.textContent = "";
  setSettingsReady(true);
  await renderSettingsStatus();
  await loadLlmProfiles();
  // 已有 API key 时静默拉取实时模型列表（合并进候选）
  if (seq === settingsLoadSeq && !dirtyPages.has("settings") && s.llm_api_key && !s.llm_mock) refreshModelList(true);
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
    for (const name of ["Llm", "Napcat", "Vector"]) {
      setBadge("badge" + name, "未知", "unknown");
      $("#desc" + name).textContent = readFailed(reasonOf(e));
    }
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
  if (!settingsReady) return;
  const body = Object.fromEntries(Object.entries(collectSettings()).filter(([key, value]) => {
    if (value === null) return false;
    const previous = settingsSnapshot[key];
    if (typeof value === "string") return value !== String(previous ?? "");
    if (typeof value === "boolean") return value !== Boolean(previous);
    return value !== previous;
  }));
  const keys = Object.keys(body);
  if (!keys.length) {
    renderSettingsForm(settingsSnapshot);
    toast("没有修改");
    return true;
  }
  const s = await api("/api/settings", { method: "PUT", body });
  settingsSnapshot = s;
  for (const key in SET_FIELD_IDS) setVal(SET_FIELD_IDS[key], s[key]);
  const effects = new Set(keys.map(key => s._effects?.[key] ?? (key === "napcat_qq" ? "restart" : "live")));
  const notes = [];
  if (effects.has("live")) notes.push("即时修改已生效");
  if (effects.has("restart")) {
    notes.push(keys.length === 1 && keys[0] === "napcat_qq"
      ? "NapCat 免扫码需 docker compose up -d 后生效"
      : "重启项需重启对应服务后生效");
  }
  if (effects.has("unused")) notes.push("未使用的设置当前不生效");
  toast(effects.size === 1 && effects.has("live") ? "设置已保存并即时生效" : `设置已保存（${notes.join("；")}）`);
  await renderSettingsStatus();
  // 保存后自动做连通性测试，所见即所得
  if (keys.some(key => key.startsWith("llm_")) && s.llm_api_key && !s.llm_mock) testSettings("llm");
  if (keys.some(key => key.startsWith("napcat_"))) testSettings("napcat");
  return true;
}

$("#btnSettingsSave").addEventListener("click", async () => {
  if (!settingsReady || savingPages.has("settings")) return;
  setDraftSaving("settings", true);
  setSettingsEditable(false);
  try {
    if (await saveSettings()) setDraftDirty("settings", false);
  } catch (e) {
    toast("保存失败：" + e.message, true);
  } finally {
    setDraftSaving("settings", false);
    setSettingsEditable(true);
  }
});
setSettingsReady(false);
watchDraft("settings", "#page-settings", settingsFields, loadSettings);
$("#btnSettingsRefresh")?.addEventListener("click", () => {
  loadSettings().catch((e) => toast("读取设置失败：" + reasonOf(e), true));
});

/* ---------------- QQ 接入页（自研 UI，不嵌 NapCat WebUI） ---------------- */

/* 状态唯一来源：/api/napcat/status（聚合端点，phase 状态机）
   phase: stopped / starting / awaiting_scan / connected / online / error */
const NAPCAT_PHASE_MAP = {
  online: ["已登录", "badge-ok"],
  connected: ["已连接", "badge-warn"],
  starting: ["启动中", "badge-warn"],
  awaiting_scan: ["需扫码登录", "badge-err"],
  stopped: ["未运行", "badge-err"],
  error: ["错误", "badge-err"],
};

let napcatStatusSeq = 0;

async function loadNapcatStatus(background) {
  const seq = ++napcatStatusSeq;
  try {
    const st = await api("/api/napcat/status", {}, { background });
    if (seq !== napcatStatusSeq) return;
    renderNapcatState(st);
  } catch (e) {
    if (seq !== napcatStatusSeq) return;
    setBadge("qqBadge", "读取失败", "err");
    $("#qqHint").textContent = readFailed(reasonOf(e));
    setVal("qqConnState", "未知");
    setVal("napcatProcessStatus", "未知");
    setVal("napcatProcessPid", "-");
    $("#napcatProcessError").textContent = "";
    setVal("qqBotId", "未登录");
    setVal("qqBotName", "未登录");
  }
}

async function loadQqStatus(background = false) {
  if (background && (currentTab !== "qq" || document.hidden)) return;
  await Promise.all([loadNapcatStatus(background), loadQqbotStatus(background)]);
}

async function loadQQ(background = false) {
  await Promise.all([loadQqStatus(background), background ? undefined : loadQqbot()]);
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

  // 状态卡（进程 + 登录信息合一，语义键值列表）
  setVal("qqBotId", botId || "未登录");
  setVal("qqBotName", botName || "未登录");
  setVal("qqConnState", st.connected ? "已连接" : "未连接");
  const modeLabel = { native: "Native（BotHeart 托管）", container: "内置（all-in-one 容器）", docker: "Docker（独立容器托管）" };
  setVal("napcatProcessMode", modeLabel[st.mode] || st.mode || "未知");
  setVal("napcatProcessStatus", st.status_text || "未知");
  setVal("napcatProcessPid", st.pid || "-");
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
      setTimeout(loadQqStatus, 2000, true);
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
    setTimeout(loadQqStatus, 1000, true);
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
      setTimeout(loadQqStatus, 2000, true);
    } else {
      toast("重启失败：" + (res.error || "未知"), true);
    }
  } catch (e) {
    toast("重启失败：" + e.message, true);
  }
});

$("#btnNapcatRefresh").addEventListener("click", () => loadQQ());

/* ---- QQ 官方 bot（开放平台）：状态来自 /api/qqbot/status，凭据来自打码后的 /api/settings ---- */

const QQBOT_STATE_MAP = {
  disabled: ["未启用", "badge-unknown"],
  connecting: ["连接中", "badge-warn"],
  online: ["在线", "badge-ok"],
  fatal: ["已停用", "badge-err"],
  error: ["异常", "badge-err"],
};

async function loadQqbotStatus(background = false) {
  try {
    renderQqbotState(await api("/api/qqbot/status", {}, { background }));
  } catch (e) {
    renderQqbotState({ state: "error", last_error: "状态读取失败：" + reasonOf(e) });
  }
}

let qqbotSnapshot = null;

const qqbotFields = "#qqbotAppId,#qqbotAppSecret,#qqbotEnabled";
let qqbotLoadSeq = 0;

function setQqbotEditable(editable) {
  $$(qqbotFields + ",#btnQqbotSave").forEach((el) => { el.disabled = !editable; });
}

function renderQqbotForm(s) {
  setVal("qqbotAppId", s.qqbot_app_id || "");
  // 密钥框只回填后端打码后的占位值（***），真实值不出服务端
  setVal("qqbotAppSecret", s.qqbot_app_secret || "");
  setVal("qqbotEnabled", Boolean(s.qqbot_enabled));
  qqbotSnapshot = s;
}

async function loadQqbot() {
  if (dirtyPages.has("qqbot") || savingPages.has("qqbot")) return;
  const seq = ++qqbotLoadSeq;
  const status = $("#qqbotLoadStatus");
  qqbotSnapshot = null;
  setQqbotEditable(false);
  status.textContent = "正在读取配置…";
  try {
    const s = await api("/api/settings");
    if (seq !== qqbotLoadSeq) return;
    renderQqbotForm(s);
    status.textContent = "";
    setQqbotEditable(true);
  } catch (e) {
    if (seq === qqbotLoadSeq) status.innerHTML = readErrorHtml(reasonOf(e));
  }
}

function renderQqbotState(st) {
  const [label, cls] = QQBOT_STATE_MAP[st.state] || ["未知", "badge-unknown"];
  const badge = $("#qqbotBadge");
  badge.textContent = label;
  badge.className = "badge " + cls;
  const who = st.bot_id ? `${st.bot_name || "未命名"}（${st.bot_id}）` : "";
  setVal("qqbotState", st.connected && who ? `${label} · ${who}` : label);
  $("#qqbotError").textContent = st.last_error ? "原因：" + st.last_error : "";
}

async function saveQqbotSettings() {
  if (!qqbotSnapshot || savingPages.has("qqbot")) return;
  const body = {
    qqbot_enabled: $("#qqbotEnabled").checked,
    qqbot_app_id: $("#qqbotAppId").value.trim(),
  };
  for (const key of Object.keys(body)) {
    if (body[key] === qqbotSnapshot[key]) delete body[key];
  }
  // 空密钥 = 不修改；*** 占位由后端识别并保留原值
  const secret = $("#qqbotAppSecret").value.trim();
  if (secret && secret !== "***" && secret !== (qqbotSnapshot.qqbot_app_secret || "")) body.qqbot_app_secret = secret;
  if (!Object.keys(body).length) {
    renderQqbotForm(qqbotSnapshot);
    setDraftDirty("qqbot", false);
    toast("没有修改");
    return;
  }
  setDraftSaving("qqbot", true);
  setQqbotEditable(false);
  try {
    const s = await api("/api/settings", { method: "PUT", body });
    renderQqbotForm(s);
    setDraftDirty("qqbot", false);
  } catch (e) {
    // 保存失败保留用户已输入的内容，不整表刷新覆盖
    toast("保存失败：" + reasonOf(e), true);
    return;
  } finally {
    setDraftSaving("qqbot", false);
    setQqbotEditable(true);
  }
  toast("QQ 官方 bot 配置已保存，连接按新配置重载");
  setTimeout(loadQqStatus, 2000, true);
}

$("#btnQqbotSave").addEventListener("click", saveQqbotSettings);
setQqbotEditable(false);
watchDraft("qqbot", "#qqbotCard", qqbotFields, loadQqbot);

$("#btnQqbotReload").addEventListener("click", async () => {
  try {
    await api("/api/qqbot/reload", { method: "POST" });
    toast("QQ 官方 bot 连接已重载");
    setTimeout(loadQqStatus, 2000, true);
  } catch (e) {
    toast("重载失败：" + reasonOf(e), true);
  }
  await loadQqbotStatus();
});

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
    container.innerHTML = readErrorHtml(reasonOf(e));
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
          <p>成员：${esc(g.member_count ?? "?")} / ${esc(g.max_member_count ?? "?")}</p>
        </div>
      </div>
    `).join("");
    toast("已加载 " + groups.length + " 个群");
  } catch (e) {
    container.innerHTML = readErrorHtml(reasonOf(e));
  }
});

// 扫码登录
const QR_POLL_EXPIRED = "二维码可能已过期，请重新获取";
const QR_REFRESH_EXPIRED = "新二维码生成超时，请重试或重启 NapCat";

function syncQrcodeButtons() {
  const busy = Boolean(qrcodeRequest || qrcodeRefreshPoller);
  $("#btnGetQrcode").disabled = busy;
  $("#btnRefreshQrcode").disabled = busy || !$("#qrcodeContainer img");
}

function stopQrcodePolling() {
  if (!qrcodeRequest && !qrcodeLoginPoller && !qrcodeRefreshPoller) return false;
  qrcodeRequest?.abort();
  qrcodeLoginPoller?.stop();
  qrcodeRefreshPoller?.stop();
  qrcodeRequest = qrcodeLoginPoller = qrcodeRefreshPoller = null;
  syncQrcodeButtons();
  return true;
}

function setQrcodeMessage(message) {
  stopQrcodePolling();
  $("#qrcodeStatus").textContent = message;
}

function renderQrcode(src) {
  const container = $("#qrcodeContainer");
  if (typeof src !== "string" || !/^data:image\/png;base64,[A-Za-z0-9+/]+={0,2}$/.test(src)) {
    container.textContent = "二维码数据异常";
    $("#qrcodeStatus").textContent = "请重新获取二维码";
    syncQrcodeButtons();
    return;
  }
  const img = document.createElement("img");
  img.src = src;
  img.alt = "QQ 登录二维码";
  img.style.cssText = "width: 180px; height: 180px; image-rendering: pixelated;";
  container.replaceChildren(img);
  $("#qrcodeStatus").textContent = "请用手机 QQ 扫码";
  qrcodeLoginPoller = startPoller({
    intervalMs: 2000,
    deadlineMs: 120000,
    onTimeout: () => setQrcodeMessage(QR_POLL_EXPIRED),
    onUnauthorized: () => setQrcodeMessage("未授权，请登录后重新获取二维码"),
    async fn(signal) {
      const st = await api("/api/napcat/login_status", { signal }, { background: true });
      if (signal.aborted || document.hidden || !st?.isLogin) return;
      container.innerHTML = '<span class="hint" style="color: var(--ok, #2ecc71)">已登录</span>';
      setQrcodeMessage("");
      loadQQ(true);
      toast("QQ 登录成功");
    },
  });
  syncQrcodeButtons();
}

async function loadQrcode(refresh = false) {
  if (currentTab !== "qq" || qrcodeRequest || qrcodeRefreshPoller) return;
  stopQrcodePolling();
  const container = $("#qrcodeContainer");
  const status = $("#qrcodeStatus");
  if (!refresh) container.innerHTML = '<span class="hint">获取中…</span>';
  status.textContent = refresh ? "等待新二维码生成…" : "正在获取二维码…";
  const controller = new AbortController();
  qrcodeRequest = controller;
  const { signal } = controller;
  const started = Date.now();
  const timer = setTimeout(() => controller.abort(), 10000);
  syncQrcodeButtons();
  try {
    if (!refresh) {
      const res = await api("/api/napcat/qrcode", { signal });
      if (qrcodeRequest !== controller || signal.aborted) return;
      if (res?.png_base64) renderQrcode(res.png_base64);
      else {
        container.innerHTML = '<span class="hint">获取失败</span>';
        status.textContent = "请确认 NapCat 已启动";
      }
      return;
    }

    await api("/api/napcat/refresh_qrcode", { method: "POST", signal });
    if (qrcodeRequest !== controller || signal.aborted) return;
    qrcodeRefreshPoller = startPoller({
      intervalMs: 1500,
      deadlineMs: Math.max(0, 20000 - (Date.now() - started)),
      onTimeout: () => setQrcodeMessage(QR_REFRESH_EXPIRED),
      onUnauthorized: () => setQrcodeMessage("未授权，请登录后重试"),
      async fn(signal) {
        const res = await api("/api/napcat/qrcode", { signal }, { background: true });
        if (signal.aborted || document.hidden || !res?.png_base64 || !res.mtime || res.mtime < started / 1000 - 1) return;
        qrcodeRefreshPoller.stop();
        qrcodeRefreshPoller = null;
        renderQrcode(res.png_base64);
      },
    });
  } catch (e) {
    if (qrcodeRequest !== controller) return;
    if (!refresh) container.innerHTML = '<span class="hint">获取失败</span>';
    status.textContent = signal.aborted ? "二维码请求超时，请重试" : readFailed(reasonOf(e));
  } finally {
    clearTimeout(timer);
    if (qrcodeRequest === controller) {
      qrcodeRequest = null;
      syncQrcodeButtons();
    }
  }
}

$("#btnGetQrcode").addEventListener("click", () => loadQrcode());
$("#btnRefreshQrcode").addEventListener("click", () => loadQrcode(true));

/* ---------------- 人设页 ---------------- */

let personaExamples = [];
let personaLoaded = false;
let personaLoading = false;
const personaFields = "#page-persona input[id^='p'],#page-persona textarea[id^='p'],#exampleList input";

function setPersonaEditable(editable) {
  $$(personaFields + ",#exampleList button,#btnAddExample,#btnPersonaSave").forEach((el) => { el.disabled = !editable; });
}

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
      if (!personaLoaded || savingPages.has("persona")) return;
      setDraftDirty("persona", true);
      personaExamples.splice(i, 1);
      renderExamples();
    });
    row.appendChild(labelWrap("用户", u));
    row.appendChild(labelWrap("Bot", b));
    row.appendChild(del);
    box.appendChild(row);
  });
}

async function loadPersona(p) {
  p ??= await api("/api/persona");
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
  personaExamples = (p.dialogue_examples || []).map((ex) => ({
    user: String(ex?.user ?? ""),
    bot: String(ex?.bot ?? ""),
  }));
  renderExamples();
  renderPersonaLayers(p);
}

async function loadPersonaPage() {
  if (personaLoading || dirtyPages.has("persona") || savingPages.has("persona")) return;
  loadGrowth({ reset: true });
  personaLoading = true;
  const status = $("#personaLoadStatus");
  personaLoaded = false;
  setPersonaEditable(false);
  status.textContent = "正在读取人设…";
  try {
    await loadPersona();
    personaLoaded = true;
    setPersonaEditable(true);
    status.textContent = "";
  } catch (e) {
    status.innerHTML = readErrorHtml(reasonOf(e));
  } finally {
    personaLoading = false;
  }
}

$("#btnAddExample").addEventListener("click", () => {
  if (!personaLoaded || savingPages.has("persona")) return;
  setDraftDirty("persona", true);
  personaExamples.push({ user: "", bot: "" });
  renderExamples();
});

$("#btnPersonaSave").addEventListener("click", async () => {
  if (!personaLoaded || savingPages.has("persona")) return;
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
  setDraftSaving("persona", true);
  setPersonaEditable(false);
  try {
    const saved = await api("/api/persona", { method: "PUT", body: card });
    await loadPersona(saved);
    setDraftDirty("persona", false);
    toast("人设已保存");
  } catch (e) {
    toast("保存失败：" + reasonOf(e), true);
  } finally {
    setDraftSaving("persona", false);
    setPersonaEditable(true);
  }
});
setPersonaEditable(false);
watchDraft("persona", "#page-persona", personaFields, loadPersonaPage);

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
    list.innerHTML = e && e.status === 503
      ? "<p class='empty-state error-state' role='status'>成长服务未启用（HTTP 503）：先在「设置 → 人格成长」开启并保存，然后重启服务（启动时未装配，重新开启需重启），再点「刷新成长」。只刷新不会让服务装配。</p>"
      : readErrorHtml(reasonOf(e));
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
    if (m.status === "archived") {
      const restore = document.createElement("button");
      restore.type = "button";
      restore.className = "mem-act";
      restore.textContent = "恢复记忆";
      restore.addEventListener("click", async () => {
        restore.disabled = true;
        try {
          await api("/api/memories/" + encodeURIComponent(m.id) + "/restore", { method: "POST" });
          toast("记忆已恢复，可在有效记忆中查看");
          await loadMemories();
          loadStatus();
          loadStoryFacts().catch((e) => console.warn("[BHStory] 记忆恢复后事实刷新失败", e));
        } catch (e) {
          toast("恢复记忆失败：" + reasonOf(e), true);
        } finally {
          restore.disabled = false;
        }
      });
      card.querySelector(".meta").appendChild(restore);
    }
    if (m.source_message_id) {
      /* 记忆有来源消息时给一条真实可达的入口：删除原文（消息/经历/记忆/成长联动） */
      const forget = document.createElement("button");
      forget.type = "button";
      forget.className = "mem-act";
      forget.textContent = "删除原文并清理";
      forget.addEventListener("click", () => void forgetFromMemory(m));
      card.querySelector(".meta").appendChild(forget);
    }
    const deleteButton = card.querySelector(".del");
    deleteButton.addEventListener("click", async () => {
      if (deleteButton.disabled || !await uiConfirm("删除这条记忆？删除后无法恢复。", { title: "删除记忆", okText: "删除" })) return;
      deleteButton.disabled = true;
      try {
        await api("/api/memories/" + encodeURIComponent(m.id), { method: "DELETE" });
        toast("已删除");
        loadMemories();
        loadStatus();
        loadStoryFacts().catch((e) => console.warn("[BHStory] 记忆删除后事实刷新失败", e));
      } catch (e) {
        toast(e.message, true);
      } finally {
        deleteButton.disabled = false;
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
  const logNotice = "聊天日志可能仍留有正文，按日志保留期清理（默认 14 天）。";
  if (!await uiConfirm(
    "将物理删除 " + ids.length + " 条原文，以及由它整理出的经历与记忆，" +
    "并让只靠这些原文支撑的成长认识退役。\n" + logNotice + "\n确定继续？",
    { title: "物理删除原文（第 1/2 步）", okText: "继续" }))
    return null;
  if (!await uiConfirm("再次确认：删除后无法恢复（压缩摘要与人物画像需之后重新生成）。",
    { title: "物理删除原文（第 2/2 步）", okText: "确认永久删除" }))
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
      result.experiences + " 条，成长条目 " + result.growth_items + " 条。" + logNotice;
  }
  toast("已删除原文并清理。" + logNotice);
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

const listReads = new WeakMap();

async function readPanelList(rows, state, url) {
  listReads.get(rows)?.abort();
  const request = new AbortController();
  listReads.set(rows, request);
  state.dataset.emptyText ??= state.textContent;
  rows.textContent = "";
  rows.setAttribute("aria-busy", "true");
  state.textContent = "正在读取…";
  state.classList.remove("hidden");
  try {
    const data = await api(url, { signal: request.signal });
    if (listReads.get(rows) !== request) return null;
    if (!data) throw new Error("服务器返回空响应");
    state.textContent = state.dataset.emptyText;
    return data;
  } catch (error) {
    if (listReads.get(rows) === request) {
      state.textContent = error?.unauthorized ? "未授权，请登录后重试。" : readFailed(reasonOf(error));
    }
    return null;
  } finally {
    if (listReads.get(rows) === request) {
      listReads.delete(rows);
      rows.removeAttribute("aria-busy");
    }
  }
}

async function loadPersons() {
  const box = $("#personList");
  const state = $("#personListState");
  const persons = await readPanelList(box, state, "/api/persons");
  if (!persons) return;
  storyFacts.personCount = persons.length;
  syncStory();
  if (!persons.length) return;
  state.classList.add("hidden");
  const platformNames = { qq: "QQ", qqbot: "QQ 官方 bot", weixin: "微信", discord: "Discord", telegram: "Telegram" };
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
      "<option value='qqbot'>QQ 官方 bot</option>" +
      "<option value='weixin'>微信</option>" +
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

/* ---------------- 阅读页 ---------------- */

const READING_KIND_LABELS = {
  novel_cn: "中文小说", novel_foreign: "外国小说", philosophy_cn: "中国哲学",
  philosophy_west: "西方哲学", marxist: "马克思主义", game: "游戏",
};
const READING_RISK_LABELS = { low: "低风险", medium: "中风险", high: "高风险" };
const READING_TEXT_LABELS = {
  public_domain: "公版全文", user_provided: "用户提供原文", summary_only: "只读摘要",
};
const READING_SOURCE_LABELS = {
  author: "作者主张", character: "角色立场", narrative: "叙事呈现", world: "世界设定", reader: "读者视角",
};
const READING_STATUS = {
  candidate: { label: "自动候选", cls: "badge-unknown", note: "结构门禁写入、尚未进入审阅队列" },
  observing: { label: "待审阅", cls: "badge-warn", note: "人工采纳后才会进入提示词注入" },
  adopted: { label: "已采纳", cls: "badge-ok", note: "正在注入对话；可撤回" },
  rejected: { label: "已拒绝", cls: "badge-err", note: "保留理由，不注入" },
  retired: { label: "已撤回", cls: "badge-unknown", note: "曾采纳，已停止注入" },
};
const READING_EVENT_LABELS = {
  created: "候选创建", observing: "进入待审阅", adopted: "已采纳", rejected: "已拒绝",
  retired: "已撤回", conflict: "版本冲突", illegal: "非法迁移", missing: "候选缺失",
  gate_rejected: "结构门禁拒绝", propose_failed: "提案失败", plan_failed: "选书失败",
  failed: "段落抽取失败", truncated: "观点超限截断",
};
const READING_ACTIONS = {
  adopt: { label: "采纳", done: "已采纳", danger: false },
  reject: { label: "拒绝", done: "已拒绝", danger: true },
  retire: { label: "撤回", done: "已撤回", danger: true },
};
/* 模型评审轴：与人工状态分开显示。allow 只是语义通过，不是 adopt；
   review 是模型不确定，仍需人决定；reject 不建立候选。 */
const READING_REVIEW_VERDICTS = {
  allow: { label: "语义通过", cls: "badge-ok", note: "仍需人工采纳，不等于已采纳" },
  review: { label: "待人工复核", cls: "badge-warn", note: "模型不确定，人工可采纳或拒绝" },
  reject: { label: "语义拒绝", cls: "badge-err", note: "不建立候选，没有采纳动作" },
};
/* 执行失败不是模型结论：不猜成 allow，单独列类别与原因。 */
const READING_REVIEW_FAILURES = {
  llm_error: "模型调用失败",
  parse_error: "输出解析失败",
  missing_result: "评审结果缺失",
  duplicate_index: "评审编号重复",
  invalid_verdict: "评审结论非法",
  foundations_unavailable: "人格根基不可用",
};

let readingItems = [];
let readingCursor = null;
let readingOpenId = "";
let readingDetailCache = new Map();
let readingSubmitting = new Set();
let readingListSeq = 0;
let readingDrafts = new Map();
let readingReviews = [];
let readingReviewCursor = null;
let readingReviewSeq = 0;

function readingDetailKey(item) {
  return item.id + "@" + item.revision + "@" + item.status;
}

function readingCardNode(id) {
  return $$("#readingCandidateList .reading-item").find((el) => el.dataset.id === id) || null;
}

/* 详情接口返回的 item 才是最新 revision/status：回写列表项与卡片头，
   后续提交（以及重新展开详情）都用这份最新值，避免“刚看过详情仍被判 409”。 */
function syncReadingItemFromDetail(item, data) {
  const fresh = data && data.item;
  if (!item || !fresh) return;
  item.revision = fresh.revision;
  item.status = fresh.status;
  if (fresh.review !== undefined) item.review = fresh.review;
  if (fresh.retired_reason !== undefined) item.retired_reason = fresh.retired_reason;
  if (fresh.rejected_reason !== undefined) item.rejected_reason = fresh.rejected_reason;
  const node = readingCardNode(item.id);
  if (!node) return;
  node.dataset.status = fresh.status;
  const idEl = node.querySelector(".reading-id");
  if (idEl) idEl.textContent = "r" + fresh.revision + " · " + fresh.id;
}


function setReadingServiceState(state, text) {
  const el = $("#readingServiceState");
  if (!el) return;
  const map = {
    probing: ["badge-unknown", "检测中…"],
    ready: ["badge-ok", "阅读服务可用"],
    off: ["badge-unknown", "未装配 · HTTP 503"],
    denied: ["badge-err", "未授权 · HTTP 401"],
    error: ["badge-err", "读取失败"],
  };
  const hit = map[state] || map.error;
  el.className = "badge " + hit[0];
  el.textContent = text || hit[1];
  const hint = $("#readingServiceHint");
  if (!hint) return;
  if (state === "off") {
    hint.textContent = "阅读服务未启用（HTTP 503）：这里的每一块都不会显示书目、候选或事件，也不会把失败画成空列表。先在「设置 → 阅读塑造」开启并保存，再重启服务（启动时未装配，重新开启需重启），然后点「刷新全部」。";
  } else if (state === "denied") {
    hint.textContent = "未授权（HTTP 401）：请先用管理 token 登录。页面不会把未授权的读取显示成空数据。";
  } else if (state === "error") {
    hint.textContent = "本次读取失败，页面保留失败原因，不改成空列表或“已完成”。";
  } else if (state === "ready") {
    hint.textContent = "只读浏览与人工审阅在同一屏完成：书目/计划/抽取/生成都产出真实库记录。模型评审与人工状态分开展示；模型 allow 仍需人工采纳，review 也可由人工决定，采纳与撤回只由人操作。";
  } else {
    hint.textContent = "阅读模块未启用时，这一页只说明不可用；不会显示空书目、空候选或任何“已采纳”。";
  }
}

function readingFailHtml(e) {
  if (e && e.status === 503) {
    return "<p class='empty-state error-state' role='status'>阅读服务未启用（HTTP 503）：" + esc(reasonOf(e)) +
      "。先在「设置 → 阅读塑造」开启并保存，然后重启服务（启动时未装配，重新开启需重启），再点「刷新全部」；只刷新不会让服务装配。</p>";
  }
  return readErrorHtml(reasonOf(e));
}

function readingUnavailable(e) {
  if (e && e.status === 401) setReadingServiceState("denied");
  else if (e && e.status === 503) setReadingServiceState("off");
  else setReadingServiceState("error");
  const html = readingFailHtml(e);
  const catalog = $("#readingCatalog");
  if (catalog) catalog.innerHTML = "";
  const catalogState = $("#readingCatalogState");
  if (catalogState) catalogState.innerHTML = html;
  const list = $("#readingCandidateList");
  if (list) list.innerHTML = html;
  const listState = $("#readingListState");
  if (listState) listState.textContent = "";
  const events = $("#readingEventList");
  if (events) events.innerHTML = "";
  const eventState = $("#readingEventState");
  if (eventState) eventState.innerHTML = html;
  const reflections = $("#readingReflectionList");
  if (reflections) reflections.innerHTML = html;
  const reflectionState = $("#readingReflectionState");
  if (reflectionState) reflectionState.textContent = "";
  const summaries = $("#readingSummaryList");
  if (summaries) summaries.innerHTML = html;
  const summaryState = $("#readingSummaryState");
  if (summaryState) summaryState.textContent = "";
  const reviews = $("#readingReviewList");
  if (reviews) reviews.innerHTML = html;
  const reviewState = $("#readingReviewState");
  if (reviewState) reviewState.textContent = "";
  const reviewsMore = $("#btnReadingReviewsMore");
  if (reviewsMore) reviewsMore.classList.add("hidden");
  const reviewInfo = $("#readingReviewInfo");
  if (reviewInfo) reviewInfo.textContent = "";
  $("#btnReadingMore").classList.add("hidden");
  $("#readingPageInfo").textContent = "";
}

function readingWorkHtml(work) {
  const tags = (work.tags || []).map((tag) => "<span class='reading-tag'>" + esc(tag) + "</span>").join("");
  return "<li class='reading-work' data-work='" + esc(work.id) + "'>" +
    "<div class='reading-work-main'>" +
      "<b>" + esc(work.title) + "</b> " +
      "<span class='muted'>" + esc(work.author) + " · " + esc(READING_KIND_LABELS[work.kind] || work.kind) + "</span>" +
      "<p class='hint'>" + tags + "<span class='reading-risk'>" + esc(READING_RISK_LABELS[work.risk] || work.risk) + "</span>" +
      " · " + esc(READING_TEXT_LABELS[work.text] || work.text) + " · " + esc(work.use || "未注明用途") + "</p>" +
    "</div>" +
    "<div class='reading-work-actions'>" +
      "<code>" + esc(work.id) + "</code>" +
      "<button class='btn btn-sm' type='button' data-reading-work='" + esc(work.id) + "'>用作抽取</button>" +
    "</div>" +
  "</li>";
}

async function loadReadingCatalog() {
  const params = new URLSearchParams();
  const kind = $("#readingKind").value;
  const tag = $("#readingTag").value.trim();
  const risk = $("#readingRisk").value;
  if (kind) params.set("kind", kind);
  if (tag) params.set("tag", tag);
  if (risk) params.set("risk", risk);
  const state = $("#readingCatalogState");
  state.textContent = "正在读取书目…";
  $("#readingCatalog").innerHTML = "";
  try {
    const data = await api("/api/reading/catalog" + (params.toString() ? "?" + params.toString() : ""));
    const works = data.works || [];
    state.textContent = "共 " + works.length + " 部";
    $("#readingCatalog").innerHTML = works.length
      ? works.map(readingWorkHtml).join("")
      : "<li class='empty-state' role='status'>没有匹配的书目。放宽类别/标签/风险后再试；这不代表目录为空。</li>";
  } catch (e) {
    state.innerHTML = readingFailHtml(e);
    throw e;
  }
}

function readingPlanWorksHtml(works) {
  if (!works.length) return "<p class='hint'>计划返回 0 部书。</p>";
  return "<p class='hint'>模型给出 " + works.length + " 部：</p><ul class='reading-works'>" + works.map(readingWorkHtml).join("") + "</ul>";
}

async function readingPlan() {
  const gaps = splitList($("#readingPlanGaps").value);
  const limitRaw = $("#readingPlanLimit").value.trim();
  const body = { gaps };
  if (limitRaw) body.limit = Number(limitRaw);
  const feedback = $("#readingPlanFeedback");
  const box = $("#readingPlanResult");
  feedback.textContent = "正在让模型选书…";
  box.innerHTML = "";
  try {
    const data = await api("/api/reading/plan", { method: "POST", body }, { timeoutMs: 0 });
    feedback.textContent = "计划已返回";
    box.innerHTML = readingPlanWorksHtml(data.works || []);
  } catch (e) {
    feedback.textContent = "";
    box.innerHTML = readingFailHtml(e);
  }
}

function readingNoteHtml(note) {
  if (!note || !Object.keys(note).length) return "<p class='hint'>本轮没有写入作品卡（模型未给出作品级内容）。</p>";
  const rows = [
    ["核心冲突", note.core_conflict], ["处境", note.setting], ["文本结论", note.conclusion],
  ].filter((row) => row[1]);
  const questions = note.open_questions || [];
  return "<dl class='reading-note'>" +
    rows.map((row) => "<dt>" + esc(row[0]) + "</dt><dd>" + esc(row[1]) + "</dd>").join("") +
    (questions.length ? "<dt>未解问题</dt><dd>" + questions.map((q) => esc(q)).join(" ｜ ") + "</dd>" : "") +
  "</dl>";
}

async function readingIngest() {
  const workId = $("#readingWorkId").value.trim();
  const raw = $("#readingPassages").value;
  const passages = raw.split(/\n\s*\n/).map((p) => p.trim()).filter(Boolean);
  const feedback = $("#readingIngestFeedback");
  const box = $("#readingIngestResult");
  if (!workId) {
    toast("请先填写或带入作品 id", true);
    $("#readingWorkId").focus();
    return;
  }
  if (!passages.length) {
    toast("请先粘贴至少一段原文", true);
    $("#readingPassages").focus();
    return;
  }
  const button = $("#btnReadingIngest");
  if (button.disabled) return;
  button.disabled = true;
  feedback.textContent = "正在抽取 " + passages.length + " 段…";
  box.innerHTML = "";
  try {
    const data = await api("/api/reading/works/" + encodeURIComponent(workId) + "/ingest", {
      method: "POST", body: { passages },
    }, { timeoutMs: 0 });
    feedback.textContent = "入库完成";
    box.innerHTML =
      "<p class='reading-result-line'>作品 <code>" + esc(data.work_id) + "</code>：新增观点 " +
      "<b>" + (data.viewpoint_ids || []).length + "</b> 条、张力 <b>" + (data.tension_ids || []).length +
      "</b> 条" + (data.failed ? "、失败 <b class='reading-bad'>" + esc(data.failed) + "</b> 段" : "") + "。</p>" +
      readingNoteHtml(data.note) +
      (data.failed ? "<p class='hint'>失败段没有写入任何内容，原因见下方「阅读事件」里 work_id 相同的 failed 事件。</p>" : "");
    await loadReadingEvents();
    await loadReadingCatalog().catch(() => {});
  } catch (e) {
    feedback.textContent = "";
    box.innerHTML = readingFailHtml(e);
  } finally {
    button.disabled = false;
  }
}

async function readingIngestLocal() {
  const workId = $("#readingWorkId").value.trim();
  const feedback = $("#readingIngestFeedback");
  const box = $("#readingIngestResult");
  if (!workId) {
    toast("请先填写或带入作品 id", true);
    $("#readingWorkId").focus();
    return;
  }
  const button = $("#btnReadingLocalImport");
  if (button.disabled) return;
  button.disabled = true;
  feedback.textContent = "正在从本地目录读取并抽取…";
  box.innerHTML = "";
  try {
    // 只传作品 id，目录固定由后端配置决定；不接受任意服务器路径
    const data = await api("/api/reading/works/" + encodeURIComponent(workId) + "/ingest-local", {
      method: "POST",
    }, { timeoutMs: 0 });
    feedback.textContent = "本地导入完成";
    const sources = (data.sources || []).map((name) => esc(name)).join("、");
    box.innerHTML =
      "<p class='reading-result-line'>作品 <code>" + esc(data.work_id) + "</code>：从 " +
      "<b>" + (data.sources || []).length + "</b> 个文件送出 " +
      "<b>" + esc(data.passages) + "</b> 段交给模型" +
      (sources ? "（" + sources + "）" : "") + "，新增观点 " +
      "<b>" + (data.viewpoint_ids || []).length + "</b> 条、张力 <b>" + (data.tension_ids || []).length +
      "</b> 条" + (data.failed ? "、失败 <b class='reading-bad'>" + esc(data.failed) + "</b> 段" : "") + "。</p>" +
      readingNoteHtml(data.note) +
      (data.failed
        ? "<p class='hint'>失败段没有写入任何内容，原因见下方「阅读事件」里 work_id 相同的 failed 事件。</p>"
        : "");
    await loadReadingEvents();
    await loadReadingCatalog().catch(() => {});
  } catch (e) {
    // 503（未装配）、404（目录没有可导入文件）、422（使用策略/路径/编码/大小）都显示后端真实 detail
    feedback.textContent = "";
    box.innerHTML = readingFailHtml(e);
  } finally {
    button.disabled = false;
  }
}

function readingReviewOf(item) {
  const review = item && item.review;
  return review && typeof review === "object" ? review : null;
}

function readingReviewMeta(review) {
  if (!review || !review.verdict) return null;
  return READING_REVIEW_VERDICTS[review.verdict] ||
    { label: String(review.verdict), cls: "badge-unknown", note: "未知模型结论" };
}

function readingReviewFailureLabel(kind) {
  return kind ? (READING_REVIEW_FAILURES[kind] || String(kind)) : "";
}

/* 模型评审与人工生命周期是两条独立轴：这里只画模型轴，不把 allow 画成已采纳，
   也不把执行失败画成模型结论。 */
function readingModelAxisHtml(item) {
  const review = readingReviewOf(item);
  if (!review) {
    return "<span class='reading-axis'><span class='reading-axis-label'>模型评审</span>" +
      "<span class='badge badge-unknown'>历史未记录</span>" +
      "<span class='reading-status-note'>不能视为语义通过</span></span>";
  }
  const failure = readingReviewFailureLabel(review.failure_kind);
  if (failure) {
    return "<span class='reading-axis'><span class='reading-axis-label'>模型评审</span>" +
      "<span class='badge badge-err'>执行失败</span>" +
      "<span class='reading-status-note'>未形成模型结论 · 待人工复核</span></span>";
  }
  const meta = readingReviewMeta(review) ||
    { label: "未知结论", cls: "badge-unknown", note: "服务端未给出可识别结论" };
  return "<span class='reading-axis'><span class='reading-axis-label'>模型评审</span>" +
    "<span class='badge " + meta.cls + "'>" + esc(meta.label) + "</span>" +
    "<span class='reading-status-note'>" + esc(meta.note) + "</span></span>";
}

function readingManualAxisHtml(item) {
  const status = readingStatusOf(item);
  return "<span class='reading-axis'><span class='reading-axis-label'>人工状态</span>" +
    "<span class='badge " + status.cls + "'>" + esc(status.label) + "</span>" +
    (status.note ? "<span class='reading-status-note'>" + esc(status.note) + "</span>" : "") +
  "</span>";
}

function readingReviewSummaryHtml(item) {
  const review = readingReviewOf(item);
  if (!review) {
    return "<p class='reading-review-line is-unknown'>模型评审历史未记录：不能当作通过；人工状态以上方“人工状态”为准。</p>";
  }
  const time = "<span class='reading-review-time'>" + esc(fmtTime(review.created_at)) + "</span>";
  const reason = String(review.reason || "").trim();
  const failure = readingReviewFailureLabel(review.failure_kind);
  if (failure) {
    return "<p class='reading-review-line reading-failure' role='status'>" +
      "<span class='reading-axis-label'>执行失败</span>" +
      "<span class='reading-review-reason'><b>" + esc(failure) + "</b>：模型没有形成真实结论，待人工复核。</span>" + time +
      "</p>" +
      "<p class='reading-review-line'><span class='reading-axis-label'>失败原因</span>" +
      "<span class='reading-review-reason'>" + esc(reason || "未给出原因") + "</span></p>";
  }
  return "<p class='reading-review-line'><span class='reading-axis-label'>模型理由</span>" +
    "<span class='reading-review-reason'>" + esc(reason || "未给出原因") + "</span>" + time + "</p>";
}

function readingCandidateBriefHtml(item) {
  return "<article class='reading-item' data-id='" + esc(item.id) + "' data-status='" + esc(item.status) + "'>" +
    "<div class='reading-head'>" +
      readingModelAxisHtml(item) +
      readingManualAxisHtml(item) +
      "<span class='reading-id'>r" + esc(item.revision) + " · " + esc(item.id) + "</span>" +
    "</div>" +
    readingReviewSummaryHtml(item) +
    "<p class='reading-content'>" + esc(item.content || "") + "</p>" +
    "<p class='reading-meta'>" + esc([
      "创建 " + fmtTime(item.created_at),
      "最近变更 " + fmtTime(item.updated_at),
      "来源作品 " + (item.support_works || []).length + " 部",
      "来源观点 " + (item.support_viewpoints || []).length + " 条",
    ].join(" ｜ ")) + "</p>" +
    (item.retired_reason ? "<p class='reading-reason'>撤回理由：" + esc(item.retired_reason) + "</p>" : "") +
    (item.rejected_reason ? "<p class='reading-reason'>拒绝理由：" + esc(item.rejected_reason) + "</p>" : "") +
    "<div class='row reading-actions'>" +
      "<button class='btn btn-sm' type='button' data-reading-act='detail'>查看根基与证据</button>" +
    "</div>" +
    readingReviewFormHtml(item) +
    "<div class='reading-detail' data-state='idle' hidden></div>" +
  "</article>";
}

function readingStatusOf(item) {
  return READING_STATUS[item.status] || { label: item.status || "未知状态", cls: "badge-unknown", note: "" };
}

function readingReviewFormHtml(item) {
  if (item.status === "observing") {
    return "<form class='reading-review-form' data-id='" + esc(item.id) + "'>" +
      "<label>审阅理由（必填）<input type='text' name='reason' maxlength='200' placeholder='例如：证据跨两部作品，边界写得具体'></label>" +
      "<p class='hint'>采纳后这条会进入人格提示词；模型 allow 不是采纳，review 也可以由你在此人工决定。</p>" +
      "<div class='row'>" +
        "<button class='btn btn-sm btn-primary' type='button' data-reading-act='adopt'>采纳</button>" +
        "<button class='btn btn-sm btn-danger' type='button' data-reading-act='reject'>拒绝</button>" +
      "</div>" +
    "</form>";
  }
  if (item.status === "adopted") {
    return "<form class='reading-review-form' data-id='" + esc(item.id) + "'>" +
      "<label>撤回理由（必填）<input type='text' name='reason' maxlength='200' placeholder='例如：与近期观察不符，停止注入'></label>" +
      "<p class='hint'>撤回后这条停止注入，历史与原模型评审记录都会保留。</p>" +
      "<div class='row'><button class='btn btn-sm btn-danger' type='button' data-reading-act='retire'>撤回</button></div>" +
    "</form>";
  }
  const note = item.status === "rejected"
    ? "这条已被拒绝，只保留记录与理由，不再注入。"
    : item.status === "retired"
      ? "这条已撤回，只保留历史与理由，不再注入。"
      : "这条停留在自动候选状态，未进入审阅队列；面板不提供操作。";
  return "<p class='hint'>" + esc(note) + "</p>";
}

function readingValueHtml(label, text) {
  const value = String(text || "").trim();
  return "<div class='reading-field'>" +
    "<h4>" + esc(label) + "</h4>" +
    "<p class='reading-value" + (value ? "" : " is-empty") + "'>" + esc(value || "未填写") + "</p>" +
  "</div>";
}

function readingEventHtml(events) {
  if (!events.length) return "<p class='hint'>没有事件。</p>";
  return events.map((ev) => {
    const label = READING_EVENT_LABELS[ev.kind] || ev.kind;
    const scopes = [];
    if (ev.candidate_id) scopes.push("候选 " + ev.candidate_id);
    if (ev.work_id) scopes.push("作品 " + ev.work_id);
    return "<li class='reading-event'>" +
      "<span class='reading-event-kind'>" + esc(label) + "</span>" +
      "<span class='reading-event-time'>" + esc(fmtTime(ev.created_at)) + "</span>" +
      (scopes.length ? "<span class='reading-event-scope'>" + esc(scopes.join(" · ")) + "</span>" : "") +
      (ev.detail ? "<span class='reading-event-detail'>" + esc(ev.detail) + "</span>" : "") +
    "</li>";
  }).join("");
}

function readingReviewDetailHtml(review) {
  const note = "<p class='hint'>模型结论只是意见：allow / review 都不等于人工采纳；review 仍可由你决定采纳或拒绝；reject 没有采纳动作。采纳后这条模型记录保持原样，不会被改写为 allow。</p>";
  if (!review) {
    return "<p class='reading-review-unknown' role='status'>历史未记录：这条候选早于结构化评审，没有模型结论可显示，不能视为通过。</p>" + note;
  }
  const meta = readingReviewMeta(review) || { label: "未知结论", cls: "badge-unknown", note: "无法识别" };
  const failure = readingReviewFailureLabel(review.failure_kind);
  const reason = String(review.reason || "").trim();
  return "<dl class='reading-note reading-review-detail'>" +
    "<dt>模型结论</dt><dd>" +
      (failure
        ? "<span class='badge badge-err'>执行失败</span> 未形成模型结论，待人工复核"
        : "<span class='badge " + meta.cls + "'>" + esc(meta.label) + "</span> " + esc(meta.note)) +
    "</dd>" +
    "<dt>失败类别</dt><dd>" + (failure ? esc(failure) : "无（这是模型的真实结论）") + "</dd>" +
    "<dt>原因</dt><dd>" + esc(reason || "未给出原因") + "</dd>" +
    "<dt>记录时间</dt><dd>" + esc(fmtTime(review.created_at)) + "</dd>" +
    "<dt>关联候选</dt><dd>" +
      (review.candidate_id ? "<code>" + esc(review.candidate_id) + "</code>" : "无（语义拒绝不建立候选）") +
    "</dd>" +
  "</dl>" + note;
}

function readingDetailHtml(data) {
  const item = data.item || {};
  const works = data.works || [];
  const viewpoints = data.viewpoints || [];
  const missingWorks = data.missing_works || [];
  const missingViewpoints = data.missing_viewpoints || [];
  const principles = data.principles || [];
  const missingHtml = [];
  if (missingWorks.length) {
    missingHtml.push("<p class='reading-missing' role='status'>缺失作品（库中已无这些记录）：" +
      missingWorks.map((id) => "<code>" + esc(id) + "</code>").join(" ") + "</p>");
  }
  if (missingViewpoints.length) {
    missingHtml.push("<p class='reading-missing' role='status'>缺失观点（引用已失效，不用候选文案补位）：" +
      missingViewpoints.map((id) => "<code>" + esc(id) + "</code>").join(" ") + "</p>");
  }
  return "<h4>边界与反例</h4>" +
    readingValueHtml("适用范围（boundary）", item.boundary) +
    readingValueHtml("反例（counterexample）", item.counterexample) +
    "<h4>来源作品</h4>" +
    (works.length
      ? "<ul class='reading-ref-list'>" + works.map((work) =>
          "<li><b>" + esc(work.title) + "</b> <span class='muted'>" + esc(work.author || "") +
          " · <code>" + esc(work.id) + "</code></span></li>").join("") + "</ul>"
      : "<p class='hint'>没有可读的来源作品行。</p>") +
    "<h4>来源观点</h4>" +
    (viewpoints.length
      ? "<ul class='reading-ref-list'>" + viewpoints.map((vp) =>
          "<li><span class='reading-source'>" + esc(READING_SOURCE_LABELS[vp.source] || vp.source) + "</span>" +
          "<span class='muted'>" + esc(vp.speaker ? vp.speaker + " · " : "") + "作品 <code>" + esc(vp.work_id) + "</code></span>" +
          "<p>" + esc(vp.claim || "") + "</p>" +
          (vp.context ? "<p class='reading-quote'>" + esc(vp.context) + "</p>" : "") + "</li>").join("") + "</ul>"
      : "<p class='hint'>没有可读的来源观点行。</p>") +
    (missingHtml.length ? "<div class='reading-missing-block'>" + missingHtml.join("") + "</div>" : "") +
    "<h4>当前人格根基（只读）</h4>" +
    (principles.length
      ? "<ul class='reading-principles'>" + principles.map((p) => "<li>" + esc(p) + "</li>").join("") + "</ul>"
      : "<p class='hint'>当前人格没有根基段。</p>") +
    "<h4>模型评审（只读）</h4>" +
    readingReviewDetailHtml(item.review) +
    "<h4>这条候选的事件</h4>" +
    "<ol class='reading-events'>" + readingEventHtml(data.events || []) + "</ol>";
}

async function fillReadingDetail(item) {
  const node = readingCardNode(item.id);
  if (!node) return;
  const box = node.querySelector(".reading-detail");
  if (!box) return;
  box.dataset.state = "loading";
  box.innerHTML = "<p class='hint'>正在读取来源、根基与事件…</p>";
  try {
    const data = await api("/api/reading/candidates/" + encodeURIComponent(item.id));
    syncReadingItemFromDetail(item, data);
    readingDetailCache.set(readingDetailKey(item), data);
    box.dataset.state = "loaded";
    box.innerHTML = readingDetailHtml(data);
  } catch (e) {
    box.dataset.state = "error";
    box.innerHTML = readingFailHtml(e);
  }
}

async function toggleReadingDetail(itemId) {
  const node = readingCardNode(itemId);
  if (!node) return;
  const box = node.querySelector(".reading-detail");
  const button = node.querySelector("[data-reading-act='detail']");
  const item = readingItems.find((x) => x.id === itemId);
  if (!box || !item) return;
  if (readingOpenId === itemId && !box.hidden) {
    box.hidden = true;
    readingOpenId = "";
    if (button) button.textContent = "查看根基与证据";
    return;
  }
  if (readingOpenId && readingOpenId !== itemId) {
    const prev = readingCardNode(readingOpenId);
    if (prev) {
      const prevBox = prev.querySelector(".reading-detail");
      if (prevBox) prevBox.hidden = true;
      const prevBtn = prev.querySelector("[data-reading-act='detail']");
      if (prevBtn) prevBtn.textContent = "查看根基与证据";
    }
  }
  readingOpenId = itemId;
  box.hidden = false;
  if (button) button.textContent = "收起根基与证据";
  if (box.dataset.state === "loaded") return;
  const cached = readingDetailCache.get(readingDetailKey(item));
  if (cached) {
    syncReadingItemFromDetail(item, cached);
    box.dataset.state = "loaded";
    box.innerHTML = readingDetailHtml(cached);
    return;
  }
  await fillReadingDetail(item);
}

/* 草稿 key 必须带上表单动作：同一条候选在 observing 里是「采纳/拒绝」表单，在 adopted 里是「撤回」表单。
   只按 data-id 存会把 observing 填的理由回填进外部采纳后的「撤回理由」框。 */
function readingDraftKey(form) {
  if (!form) return "";
  const id = form.dataset.id || "";
  const acts = Array.prototype.map.call(
    form.querySelectorAll("[data-reading-act]"),
    (btn) => btn.dataset.readingAct || "",
  ).filter((act) => act && act !== "detail");
  return id + "|" + acts.sort().join("+");
}

function restoreReadingDrafts() {
  if (!readingDrafts.size) return;
  $$("#readingCandidateList .reading-review-form").forEach((form) => {
    const draft = readingDrafts.get(readingDraftKey(form));
    if (!draft) return;
    const input = form.querySelector('[name="reason"]');
    if (input) input.value = draft;
  });
}

function renderReadingCandidates() {
  const list = $("#readingCandidateList");
  const pageInfo = $("#readingPageInfo");
  const more = $("#btnReadingMore");
  more.disabled = false;
  if (!readingItems.length) {
    list.innerHTML = "<p class='empty-state' role='status'>当前筛选下没有候选。换状态或先生成候选；这不是读取失败。</p>";
    more.classList.add("hidden");
    pageInfo.textContent = "";
    return;
  }
  list.innerHTML = readingItems.map(readingCandidateBriefHtml).join("");
  restoreReadingDrafts();
  if (readingOpenId) {
    const node = readingCardNode(readingOpenId);
    const box = node ? node.querySelector(".reading-detail") : null;
    const item = readingItems.find((x) => x.id === readingOpenId);
    const cached = item ? readingDetailCache.get(readingDetailKey(item)) : null;
    if (box && cached) {
      box.dataset.state = "loaded";
      box.hidden = false;
      box.innerHTML = readingDetailHtml(cached);
      const button = node.querySelector("[data-reading-act='detail']");
      if (button) button.textContent = "收起根基与证据";
    }
  }
  pageInfo.textContent = "已显示 " + readingItems.length + " 条" + (readingCursor ? "，还有更多" : "，已到最后一页");
  more.classList.toggle("hidden", !readingCursor);
}

async function loadReadingCandidates({ reset = false } = {}) {
  const listState = $("#readingListState");
  const list = $("#readingCandidateList");
  const more = $("#btnReadingMore");
  const params = new URLSearchParams({ limit: String(Math.max(1, Math.min(100, Number($("#readingPageSize").value) || 20))) });
  const status = $("#readingStatus").value;
  if (status) params.set("status", status);
  if (reset) {
    readingCursor = null;
    readingItems = [];
    readingOpenId = "";
    readingDetailCache.clear();
    list.innerHTML = "<p class='hint'>正在读取候选…</p>";
    listState.textContent = "";
    more.classList.add("hidden");
    $("#readingPageInfo").textContent = "";
  } else if (readingCursor) {
    params.set("cursor", readingCursor);
  } else {
    return;
  }
  /* 每次读取领一个序号；只有最新一次可以写 DOM，旧响应直接作废，
     这样连点“下一页”或用筛选覆盖在飞请求时都不会把两页拼进同一个列表。 */
  const seq = ++readingListSeq;
  more.disabled = true;
  listState.textContent = "正在读取候选…";
  try {
    const data = await api("/api/reading/candidates?" + params.toString());
    if (seq !== readingListSeq) return;
    const page = (data.items || []).filter((item) => item && item.id);
    const merged = reset ? [] : readingItems.slice();
    const seen = new Set(merged.map((item) => item.id));
    page.forEach((item) => {
      if (seen.has(item.id)) return;
      seen.add(item.id);
      merged.push(item);
    });
    readingItems = merged;
    readingCursor = data.next_cursor || null;
    listState.textContent = "";
    renderReadingCandidates();
  } catch (e) {
    if (seq !== readingListSeq) return;
    list.innerHTML = readingFailHtml(e);
    listState.textContent = "";
    more.classList.add("hidden");
    $("#readingPageInfo").textContent = "";
  } finally {
    if (seq === readingListSeq) more.disabled = false;
  }
}

function readingReviewRecordKey(rec) {
  if (rec && rec.id != null) return "id:" + String(rec.id);
  return [rec && rec.verdict, rec && rec.candidate_id, rec && rec.created_at, rec && rec.reason].join("|");
}

function readingReviewRecordHtml(rec) {
  const meta = readingReviewMeta(rec) || { label: "未知结论", cls: "badge-unknown", note: "无法识别" };
  const failure = readingReviewFailureLabel(rec.failure_kind);
  const reason = String(rec.reason || "").trim();
  const candidate = rec.candidate_id
    ? "<span class='reading-record-candidate'>关联候选 <code>" + esc(rec.candidate_id) + "</code></span>"
    : "<span class='reading-record-candidate'>无候选（语义拒绝不建立候选，没有采纳动作）</span>";
  return "<article class='reading-record' data-verdict='" + esc(rec.verdict || "") + "'>" +
    "<div class='reading-head'>" +
      "<span class='reading-axis'><span class='reading-axis-label'>模型结论</span>" +
        (failure
          ? "<span class='badge badge-err'>执行失败</span><span class='reading-status-note'>未形成模型结论 · 待人工复核</span>"
          : "<span class='badge " + meta.cls + "'>" + esc(meta.label) + "</span><span class='reading-status-note'>" + esc(meta.note) + "</span>") +
      "</span>" +
      (failure ? "<span class='badge badge-err'>失败类别 · " + esc(failure) + "</span>" : "") +
      "<span class='reading-review-time'>" + esc(fmtTime(rec.created_at)) + "</span>" +
    "</div>" +
    "<p class='reading-content'>" + esc(rec.content || "（没有候选倾向摘要）") + "</p>" +
    "<p class='reading-review-line'><span class='reading-axis-label'>" +
      (failure ? "失败原因" : "模型理由") + "</span>" +
      "<span class='reading-review-reason'>" + esc(reason || "未给出原因") + "</span></p>" +
    "<p class='reading-meta'>" + candidate + "</p>" +
  "</article>";
}

function renderReadingReviews() {
  const list = $("#readingReviewList");
  const info = $("#readingReviewInfo");
  const more = $("#btnReadingReviewsMore");
  more.disabled = false;
  if (!readingReviews.length) {
    list.innerHTML = "<p class='empty-state' role='status'>当前筛选下没有结构化评审记录。历史候选可能没有记录，这不代表通过，也不是读取失败。</p>";
    info.textContent = "";
    more.classList.add("hidden");
    return;
  }
  list.innerHTML = readingReviews.map(readingReviewRecordHtml).join("");
  info.textContent = "已显示 " + readingReviews.length + " 条（最新在前）" + (readingReviewCursor ? "，还有更多" : "，已到最后一页");
  more.classList.toggle("hidden", !readingReviewCursor);
}

async function loadReadingReviews({ reset = false } = {}) {
  const list = $("#readingReviewList");
  const state = $("#readingReviewState");
  const info = $("#readingReviewInfo");
  const more = $("#btnReadingReviewsMore");
  if (!list) return;
  const limitInput = $("#readingReviewLimit");
  const params = new URLSearchParams({
    limit: String(Math.max(1, Math.min(100, Number(limitInput && limitInput.value) || 20))),
  });
  const verdict = $("#readingReviewVerdict").value;
  if (verdict) params.set("verdict", verdict);
  if (reset) {
    readingReviewCursor = null;
    readingReviews = [];
    list.innerHTML = "<p class='hint'>正在读取模型评审记录…</p>";
    state.textContent = "";
    info.textContent = "";
    more.classList.add("hidden");
  } else if (readingReviewCursor) {
    params.set("cursor", readingReviewCursor);
  } else {
    return;
  }
  const seq = ++readingReviewSeq;
  more.disabled = true;
  state.textContent = "正在读取模型评审记录…";
  try {
    const data = await api("/api/reading/reviews?" + params.toString());
    if (seq !== readingReviewSeq) return;
    const page = (data.items || []).filter((rec) => rec && (rec.id != null || rec.created_at || rec.verdict));
    const merged = reset ? [] : readingReviews.slice();
    const seen = new Set(merged.map(readingReviewRecordKey));
    page.forEach((rec) => {
      const key = readingReviewRecordKey(rec);
      if (seen.has(key)) return;
      seen.add(key);
      merged.push(rec);
    });
    readingReviews = merged;
    readingReviewCursor = data.next_cursor || null;
    state.textContent = "";
    renderReadingReviews();
  } catch (e) {
    if (seq !== readingReviewSeq) return;
    list.innerHTML = readingFailHtml(e);
    state.textContent = "";
    info.textContent = "";
    more.classList.add("hidden");
  } finally {
    if (seq === readingReviewSeq) more.disabled = false;
  }
}

async function loadReadingEvents() {
  const params = new URLSearchParams();
  const candidateId = $("#readingEventCandidate").value.trim();
  const workId = $("#readingEventWork").value.trim();
  const limit = Math.max(1, Math.min(200, Number($("#readingEventLimit").value) || 50));
  if (candidateId) params.set("candidate_id", candidateId);
  if (workId) params.set("work_id", workId);
  params.set("limit", String(limit));
  const state = $("#readingEventState");
  state.textContent = "正在读取事件…";
  $("#readingEventList").innerHTML = "";
  try {
    const data = await api("/api/reading/events?" + params.toString());
    const items = data.items || [];
    state.textContent = items.length ? "共 " + items.length + " 条事件（旧 → 新）" : "";
    $("#readingEventList").innerHTML = items.length
      ? readingEventHtml(items)
      : "<li class='hint'>还没有阅读事件。</li>";
  } catch (e) {
    state.innerHTML = readingFailHtml(e);
  }
}

function setReadingFormBusy(form, busy) {
  if (!form) return;
  form.querySelectorAll("[data-reading-act]").forEach((btn) => {
    if (busy) btn.disabled = true;
    else btn.disabled = false;
  });
  form.querySelectorAll("input").forEach((input) => { input.readOnly = busy; });
}

/* 409：重读详情并把列表里的这一条换成库里的新状态；绝不重发写请求。 */
async function refreshReadingCandidateAfterConflict(itemId) {
  try {
    const data = await api("/api/reading/candidates/" + encodeURIComponent(itemId));
    const fresh = data.item;
    const index = readingItems.findIndex((x) => x.id === fresh.id);
    if (index >= 0) readingItems[index] = fresh;
    readingDetailCache.set(readingDetailKey(fresh), data);
    readingOpenId = fresh.id;
    renderReadingCandidates();
    const node = readingCardNode(fresh.id);
    const box = node ? node.querySelector(".reading-detail") : null;
    if (box) {
      box.hidden = false;
      box.dataset.state = "loaded";
      box.innerHTML = readingDetailHtml(data);
    }
    return fresh;
  } catch (e) {
    readingOpenId = "";
    await loadReadingCandidates({ reset: true });
    toast("重新读取候选失败：" + reasonOf(e), true);
    return null;
  }
}

async function submitReadingReview(form, action) {
  const itemId = form.dataset.id;
  const item = readingItems.find((x) => x.id === itemId);
  const meta = READING_ACTIONS[action];
  if (!meta) return;
  if (readingSubmitting.has(itemId)) return;
  const reasonInput = form.querySelector('[name="reason"]');
  const reason = String((reasonInput && reasonInput.value) || "").trim();
  if (!item) {
    toast("这条已不在当前列表，正在刷新", true);
    await loadReadingCandidates({ reset: true });
    return;
  }
  if (!reason) {
    toast("请先填写" + meta.label + "理由", true);
    if (reasonInput) reasonInput.focus();
    return;
  }
  /* 详情可能比列表新：取详情缓存里这条的最大 revision，避免刚看过详情仍被判 409。 */
  let expectedRevision = Number(item.revision) || 0;
  readingDetailCache.forEach((data) => {
    const fresh = data && data.item;
    if (fresh && fresh.id === itemId && Number(fresh.revision) > expectedRevision) {
      expectedRevision = Number(fresh.revision);
    }
  });
  readingSubmitting.add(itemId);
  setReadingFormBusy(form, true);
  try {
    const data = await api("/api/reading/candidates/" + encodeURIComponent(itemId) + "/" + action, {
      method: "POST",
      body: { expected_revision: expectedRevision, reason },
    });
    const nextRevision = data && data.item ? data.item.revision : "?";
    toast(meta.done + "：" + itemId + "（revision → " + nextRevision + "）");
    readingDrafts.delete(readingDraftKey(form));
    readingOpenId = "";
    readingDetailCache.clear();
    await loadReadingCandidates({ reset: true });
    await loadReadingEvents();
  } catch (e) {
    if (e.status === 409) {
      toast("版本已变化：这次" + meta.label + "没有提交。正在读取最新状态。", true);
      readingDetailCache.clear();
      await refreshReadingCandidateAfterConflict(itemId);
      return;
    }
    if (e.status === 404) {
      toast("这条候选已不存在，正在刷新列表", true);
      await loadReadingCandidates({ reset: true });
      return;
    }
    toast(meta.label + "失败（HTTP " + (e.status || "?") + "）：" + e.message, true);
  } finally {
    readingSubmitting.delete(itemId);
    const node = readingCardNode(itemId);
    const liveForm = node ? node.querySelector(".reading-review-form") : form;
    setReadingFormBusy(liveForm, false);
  }
}


/* ---------------- 心的阅读回应与自我总结 ---------------- */

let readingReflections = [];
let readingReflectionOffset = 0;
let readingReflectionPageFull = false;
let readingReflectionSeq = 0;
let readingReflectionBusy = new Set();
let readingSummaries = [];

const READING_DECISION_LABELS = { adopt: "已采纳", reject: "已否决", retire: "已撤回" };
const READING_SUMMARY_STATUS = { pending: "待确认", approved: "已确认", rejected: "已否决" };

function readingReflectionHtml(row) {
  const decision = row.decision || "";
  const decided = Boolean(decision);
  const label = decided ? (READING_DECISION_LABELS[decision] || decision) : "未决定";
  const actions = decided
    ? "<span class='reading-decision'>" + esc(label) + "</span>"
    : "<button class='btn btn-sm' type='button' data-reflection='adopt' data-id='" + esc(row.id) +
        "' data-revision='" + esc(row.revision) + "'>采纳</button>" +
      "<button class='btn btn-sm' type='button' data-reflection='reject' data-id='" + esc(row.id) +
        "' data-revision='" + esc(row.revision) + "'>否决</button>";
  return "<article class='reading-reflection' data-id='" + esc(row.id) + "'>" +
    "<header><b>" + esc(row.topic) + "</b>" +
    "<span class='muted'>" + esc(fmtTime(row.created_at)) + " · " + esc(label) + "</span></header>" +
    "<p class='reading-reflection-question'>" + esc(row.question) + "</p>" +
    "<p class='reading-reflection-answer'>" + esc(row.answer || "（还没有回答）") + "</p>" +
    (row.context ? "<details><summary>材料</summary><p class='hint'>" + esc(row.context) + "</p></details>" : "") +
    "<footer>" + actions + "</footer>" +
  "</article>";
}

function renderReadingReflections() {
  const list = $("#readingReflectionList");
  const info = $("#readingReflectionInfo");
  const more = $("#btnReadingReflectionsMore");
  more.disabled = false;
  if (!readingReflections.length) {
    list.innerHTML = "<p class='empty-state' role='status'>当前筛选下没有回应。这不代表心没有回答过任何问题，先放宽决定筛选再试。</p>";
    info.textContent = "";
    more.classList.add("hidden");
    return;
  }
  list.innerHTML = readingReflections.map(readingReflectionHtml).join("");
  info.textContent = "已显示 " + readingReflections.length + " 条（最新在前）" +
    (readingReflectionPageFull ? "，还有更多" : "，已到最后一页");
  more.classList.toggle("hidden", !readingReflectionPageFull);
}

async function loadReadingReflections({ reset = false } = {}) {
  const list = $("#readingReflectionList");
  const state = $("#readingReflectionState");
  const info = $("#readingReflectionInfo");
  const more = $("#btnReadingReflectionsMore");
  if (!list) return;
  const limit = Math.max(1, Math.min(100, Number($("#readingReflectionLimit").value) || 20));
  const params = new URLSearchParams({ limit: String(limit) });
  const decision = $("#readingReflectionDecision").value;
  if (decision) params.set("decision", decision);
  if (reset) {
    readingReflections = [];
    readingReflectionOffset = 0;
    readingReflectionPageFull = false;
    list.innerHTML = "<p class='hint'>正在读取回应…</p>";
    info.textContent = "";
  }
  params.set("offset", String(readingReflectionOffset));
  const seq = ++readingReflectionSeq;
  more.disabled = true;
  state.textContent = "正在读取回应…";
  try {
    const data = await api("/api/reading/reflections?" + params.toString());
    if (seq !== readingReflectionSeq) return;
    const page = data.items || [];
    readingReflections = readingReflections.concat(page);
    readingReflectionOffset += page.length;
    readingReflectionPageFull = page.length === limit;
    state.textContent = "";
    renderReadingReflections();
  } catch (e) {
    if (seq !== readingReflectionSeq) return;
    list.innerHTML = readingFailHtml(e);
    state.textContent = "";
    info.textContent = "";
    more.classList.add("hidden");
  } finally {
    if (seq === readingReflectionSeq) more.disabled = false;
  }
}

async function decideReadingReflection(btn) {
  const id = btn.dataset.id;
  if (!id || readingReflectionBusy.has(id)) return;
  const decision = btn.dataset.reflection;
  const revision = Number(btn.dataset.revision);
  readingReflectionBusy.add(id);
  btn.disabled = true;
  try {
    await api("/api/reading/reflections/" + encodeURIComponent(id) + "/decide", {
      method: "POST",
      body: { decision, reason: "面板复核", expected_revision: revision },
    });
    toast(decision === "adopt" ? "已采纳" : "已否决");
    await loadReadingReflections({ reset: true });
  } catch (e) {
    toast("操作失败：" + reasonOf(e), true);
    btn.disabled = false;
  } finally {
    readingReflectionBusy.delete(id);
  }
}

function readingSummaryHtml(row) {
  const status = row.status || "pending";
  const label = READING_SUMMARY_STATUS[status] || status;
  const actions = status === "pending"
    ? "<button class='btn btn-sm' type='button' data-summary='approved' data-id='" + esc(row.id) +
        "' data-revision='" + esc(row.revision) + "'>确认</button>" +
      "<button class='btn btn-sm' type='button' data-summary='rejected' data-id='" + esc(row.id) +
        "' data-revision='" + esc(row.revision) + "'>否决</button>"
    : "<span class='reading-decision'>" + esc(label) + "</span>";
  return "<article class='reading-summary' data-id='" + esc(row.id) + "'>" +
    "<header><b>" + esc(label) + "</b><span class='muted'>" +
      esc(fmtTime(row.created_at)) + " · 来源 " + esc(row.source_count) + " 条</span></header>" +
    "<p class='reading-summary-body'>" + esc(row.content || "") + "</p>" +
    "<footer>" + actions + "</footer>" +
  "</article>";
}

function renderReadingSummaries() {
  const list = $("#readingSummaryList");
  if (!readingSummaries.length) {
    list.innerHTML = "<p class='empty-state' role='status'>还没有自我总结。点「让心总结」让她按全部回应自己写一份。</p>";
    return;
  }
  list.innerHTML = readingSummaries.map(readingSummaryHtml).join("");
}

async function loadReadingSummaries() {
  const state = $("#readingSummaryState");
  state.textContent = "正在读取总结…";
  try {
    const data = await api("/api/reading/self-summaries?limit=20");
    readingSummaries = data.items || [];
    state.textContent = "";
    renderReadingSummaries();
  } catch (e) {
    $("#readingSummaryList").innerHTML = readingFailHtml(e);
    state.textContent = "";
  }
}

async function createReadingSummary() {
  const state = $("#readingSummaryState");
  const btn = $("#btnReadingSummaryNew");
  state.textContent = "正在让心总结（读完全部回应，可能要几十秒）…";
  btn.disabled = true;
  try {
    const data = await api("/api/reading/self-summaries", { method: "POST" }, { timeoutMs: 0 });
    state.textContent = "已生成，等待人工确认";
    toast("总结已生成");
    await loadReadingSummaries();
    return data;
  } catch (e) {
    state.textContent = "生成失败：" + reasonOf(e);
    toast("生成失败：" + reasonOf(e), true);
    return null;
  } finally {
    btn.disabled = false;
  }
}

async function decideReadingSummary(btn) {
  const id = btn.dataset.id;
  const status = btn.dataset.summary;
  const revision = Number(btn.dataset.revision);
  if (!id || btn.disabled) return;
  btn.disabled = true;
  try {
    await api("/api/reading/self-summaries/" + encodeURIComponent(id) + "/decide", {
      method: "POST",
      body: { status, note: "面板复核", expected_revision: revision },
    });
    toast(status === "approved" ? "已确认总结" : "已否决总结");
    await loadReadingSummaries();
  } catch (e) {
    toast("操作失败：" + reasonOf(e), true);
    btn.disabled = false;
  }
}

let readingLoadSeq = 0;

function setReadingSubtab(tab) {
  const buttons = $$("#readingSubtabs .subtab");
  const panes = $$("#page-reading [data-reading-pane]");
  if (!buttons.length || !panes.length) return;
  buttons.forEach((btn) => {
    const on = btn.dataset.readingTab === tab;
    btn.classList.toggle("active", on);
    btn.setAttribute("aria-selected", on ? "true" : "false");
  });
  panes.forEach((pane) => {
    pane.classList.toggle("hidden", pane.dataset.readingPane !== tab);
  });
}

$("#readingSubtabs")?.addEventListener("click", (e) => {
  const btn = e.target.closest(".subtab[data-reading-tab]");
  if (!btn) return;
  setReadingSubtab(btn.dataset.readingTab);
});
setReadingSubtab("catalog");

async function loadReading() {
  const seq = ++readingLoadSeq;
  setReadingServiceState("probing");
  $("#readingCatalogState").textContent = "正在读取书目…";
  $("#readingCatalog").innerHTML = "";
  $("#readingListState").textContent = "正在读取候选…";
  $("#readingCandidateList").innerHTML = "";
  $("#readingEventState").textContent = "正在读取事件…";
  $("#readingEventList").innerHTML = "";
  $("#readingReviewState").textContent = "正在读取模型评审记录…";
  $("#readingReviewList").innerHTML = "";
  try {
    await loadReadingCatalog();
  } catch (e) {
    if (seq === readingLoadSeq) readingUnavailable(e);
    return;
  }
  if (seq !== readingLoadSeq) return;
  setReadingServiceState("ready");
  await Promise.allSettled([
    loadReadingCandidates({ reset: true }),
    loadReadingReviews({ reset: true }),
    loadReadingReflections({ reset: true }),
    loadReadingSummaries(),
    loadReadingEvents(),
  ]);
}

$("#btnReadingRefresh").addEventListener("click", () => {
  loadReading().catch((e) => toast("读取失败：" + reasonOf(e), true));
});
$("#btnReadingCatalog").addEventListener("click", () => {
  loadReadingCatalog().catch((e) => toast("读取书目失败：" + reasonOf(e), true));
});
$("#readingKind").addEventListener("change", () => loadReadingCatalog().catch((e) => toast(e.message, true)));
$("#readingRisk").addEventListener("change", () => loadReadingCatalog().catch((e) => toast(e.message, true)));
$("#readingCatalog").addEventListener("click", (event) => {
  const button = event.target.closest("[data-reading-work]");
  if (!button) return;
  $("#readingWorkId").value = button.dataset.readingWork;
  toast("已带入作品 id：" + button.dataset.readingWork);
});
$("#btnReadingPlan").addEventListener("click", readingPlan);
$("#btnReadingIngest").addEventListener("click", readingIngest);
$("#btnReadingLocalImport").addEventListener("click", readingIngestLocal);
$("#btnReadingPropose").addEventListener("click", async () => {
  const body = { gaps: splitList($("#readingProposeGaps").value) };
  const works = splitList($("#readingProposeWorks").value);
  if (works.length) body.work_ids = works;
  const limitRaw = $("#readingProposeLimit").value.trim();
  if (limitRaw) body.limit = Number(limitRaw);
  const feedback = $("#readingProposeFeedback");
  const box = $("#readingProposeResult");
  const button = $("#btnReadingPropose");
  if (button.disabled) return;
  button.disabled = true;
  feedback.textContent = "正在生成候选…";
  box.innerHTML = "";
  try {
    const data = await api("/api/reading/propose", { method: "POST", body }, { timeoutMs: 0 });
    const items = data.items || [];
    feedback.textContent = items.length ? "新增 " + items.length + " 条待审阅" : "本轮没有新增候选";
    box.innerHTML = items.length
      ? "<p class='hint'>已进入待审阅（下方「候选审阅」选待审阅即可看到）：</p>" +
        "<ul class='reading-proposed'>" + items.map((it) =>
          "<li><span class='badge badge-warn'>待审阅</span> <code>" + esc(it.id) + "</code> r" + esc(it.revision) +
          "<p>" + esc(it.content) + "</p></li>").join("") + "</ul>"
      : "<p class='hint'>0 条新增：模型没有给出可用条目，或全部被结构门禁拒绝。原因见下方「阅读事件」里的 gate_rejected / propose_failed。</p>";
    await loadReadingEvents();
    await loadReadingReviews({ reset: true });
    await loadReadingCandidates({ reset: true });
  } catch (e) {
    feedback.textContent = "";
    box.innerHTML = readingFailHtml(e);
  } finally {
    button.disabled = false;
  }
});
$("#btnReadingCandidates").addEventListener("click", () => {
  loadReadingCandidates({ reset: true }).catch((e) => toast(e.message, true));
});
$("#readingStatus").addEventListener("change", () => {
  loadReadingCandidates({ reset: true }).catch((e) => toast(e.message, true));
});
$("#btnReadingMore").addEventListener("click", () => {
  loadReadingCandidates().catch((e) => toast(e.message, true));
});
$("#btnReadingReviews").addEventListener("click", () => loadReadingReviews({ reset: true }));
$("#readingReviewVerdict").addEventListener("change", () => loadReadingReviews({ reset: true }));
$("#btnReadingReviewsMore").addEventListener("click", () => loadReadingReviews());
$("#btnReadingEvents").addEventListener("click", () => loadReadingEvents());
$("#btnReadingReflections").addEventListener("click", () => {
  loadReadingReflections({ reset: true }).catch((e) => toast("读取回应失败：" + reasonOf(e), true));
});
$("#readingReflectionDecision").addEventListener("change", () => {
  loadReadingReflections({ reset: true }).catch((e) => toast("读取回应失败：" + reasonOf(e), true));
});
$("#btnReadingReflectionsMore").addEventListener("click", () => {
  loadReadingReflections().catch((e) => toast("读取回应失败：" + reasonOf(e), true));
});
$("#readingReflectionList").addEventListener("click", (event) => {
  const button = event.target.closest("[data-reflection]");
  if (!button) return;
  decideReadingReflection(button);
});
$("#btnReadingSummaries").addEventListener("click", () => loadReadingSummaries());
$("#btnReadingSummaryNew").addEventListener("click", () => createReadingSummary());
$("#readingSummaryList").addEventListener("click", (event) => {
  const button = event.target.closest("[data-summary]");
  if (!button) return;
  decideReadingSummary(button);
});
$("#readingCandidateList").addEventListener("input", (event) => {
  const input = event.target.closest && event.target.closest('.reading-review-form input[name="reason"]');
  if (!input) return;
  const form = input.closest(".reading-review-form");
  if (!form || !form.dataset.id) return;
  readingDrafts.set(readingDraftKey(form), input.value);
});
$("#readingCandidateList").addEventListener("click", (event) => {
  const button = event.target.closest("[data-reading-act]");
  if (!button) return;
  const card = button.closest(".reading-item");
  if (!card) return;
  const act = button.dataset.readingAct;
  if (act === "detail") {
    toggleReadingDetail(card.dataset.id);
    return;
  }
  const form = button.closest(".reading-review-form");
  if (form) submitReadingReview(form, act);
});
$("#readingCandidateList").addEventListener("submit", (event) => {
  if (!event.target.closest(".reading-review-form")) return;
  event.preventDefault();
});

/* ---------------- 插件页 ---------------- */

const PLUGIN_SESSION_KEY = "botheart_plugin_session";
let pluginSession = "";
try { pluginSession = localStorage.getItem(PLUGIN_SESSION_KEY) || ""; } catch (e) { /* 存储不可用时保留本页选择 */ }
let pluginItems = [];
let pluginChannels = [];
let pluginChannelsError = "";
let pluginLoading = false;
let pluginPending = 0;
let pluginLoadPromise = null;

function syncPluginPageControls() {
  $("#btnPluginsRefresh").disabled = pluginLoading || pluginPending > 0;
  $("#pluginSessionSelect").disabled = pluginLoading || pluginPending > 0 || Boolean(pluginChannelsError);
}

function pluginChannelLabel(channel) {
  const kind = channel.channel_type === "group" ? "群聊" : "私聊";
  const name = channel.name || channel.channel_name || channel.display_name;
  return "[" + kind + "] " + (name ? name + " · " : "") + channel.channel_id + "（" + channel.platform + "）";
}

function renderPluginSessions() {
  const select = $("#pluginSessionSelect");
  select.replaceChildren(new Option("查看所有会话的默认策略", ""));
  pluginChannels.forEach((channel) => select.add(new Option(pluginChannelLabel(channel), channel.key)));
  if (pluginSession && !pluginChannels.some((channel) => channel.key === pluginSession)) {
    select.add(new Option("会话暂不可用 · " + pluginSession, pluginSession));
  }
  select.value = pluginSession;
  const current = pluginChannels.find((channel) => channel.key === pluginSession);
  $("#pluginSessionStatus").textContent = pluginChannelsError
    ? "会话列表读取失败：" + pluginChannelsError + "。刷新后重试；当前无法修改单独策略。"
    : pluginSession && !current
      ? "已保留所选会话，但本次列表中未找到它；当前无法修改单独策略。"
      : (current ? "当前会话：" + pluginChannelLabel(current) + "。" : "当前查看所有会话的默认策略。") +
        "选择会话不会保存策略；更改插件选项才会保存。";
  syncPluginPageControls();
}

function renderPlugins() {
  const ul = $("#pluginList");
  ul.replaceChildren();
  if (!pluginItems.length) {
    ul.innerHTML = "<li class='empty-state'>暂无插件，把插件放进 data/plugins 目录后刷新</li>";
    return;
  }
  const channel = pluginChannels.find((item) => item.key === pluginSession);
  pluginItems.forEach((pl, index) => {
    const li = document.createElement("li");
    li.className = "plugin-item";
    const label = document.createElement("label");
    label.className = "switch";
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.setAttribute("aria-label", pl.name + " 总开关");
    const slider = document.createElement("span");
    slider.className = "slider";
    slider.setAttribute("aria-hidden", "true");
    label.append(cb, slider);
    const info = document.createElement("div");
    info.className = "plugin-info";
    info.innerHTML =
      "<b>" + esc(pl.name) + "</b> " +
      "<span class='muted'>v" + esc(pl.version || "-") + " · " + esc(pl.author || "未知作者") + "</span>" +
      "<p>" + esc(pl.description || "") + "</p>";
    const controls = document.createElement("div");
    controls.className = "plugin-policy-controls";
    function policySelect(text, suffix, options) {
      const field = document.createElement("div");
      field.className = "plugin-policy-field";
      const caption = document.createElement("label");
      const select = document.createElement("select");
      select.id = "plugin-policy-" + index + "-" + suffix;
      caption.htmlFor = select.id;
      caption.textContent = text;
      select.setAttribute("aria-label", pl.name + " " + text);
      options.forEach(([value, title]) => select.add(new Option(title, value)));
      field.append(caption, select);
      controls.appendChild(field);
      return select;
    }
    const retry = document.createElement("button");
    retry.type = "button";
    retry.className = "btn";
    retry.textContent = "重试初始化";
    retry.setAttribute("aria-label", pl.name + " 重试初始化");
    controls.appendChild(retry);
    const defaults = policySelect("所有会话默认策略", "default", [["true", "默认开放"], ["false", "默认关闭"]]);
    const sessions = policySelect("当前会话单独策略", "session", [["inherit", "继承默认"], ["true", "单独开放"], ["false", "单独关闭"]]);
    const effective = document.createElement("p");
    effective.className = "plugin-effective";
    effective.id = "plugin-policy-" + index + "-status";
    effective.setAttribute("role", "status");
    effective.setAttribute("aria-live", "polite");
    [cb, defaults, sessions].forEach((control) => control.setAttribute("aria-describedby", effective.id));
    let pending = false;
    function sync() {
      const override = pl.overrides.find((item) => item.channel_key === pluginSession);
      cb.checked = pl.enabled;
      cb.disabled = pending || pluginLoading;
      const failed = pl.enabled && pl.status === "setup_failed";
      retry.hidden = !failed;
      retry.disabled = pending || pluginLoading;
      defaults.value = String(pl.default_allowed);
      defaults.disabled = pending || pluginLoading;
      sessions.value = override ? String(override.allowed) : "inherit";
      sessions.disabled = pending || pluginLoading || !channel || Boolean(pluginChannelsError);
      li.setAttribute("aria-busy", String(pending));
      let state;
      if (!pl.enabled) state = "实际状态：关闭（插件总开关已关闭）";
      else if (failed) state = "实际状态：初始化失败" + (pl.error ? "：" + pl.error : "");
      else if (!pluginSession) state = "总开关：开启；无单独设置的会话默认" + (pl.default_allowed ? "开放" : "关闭") + "，仍受整体会话闸门限制";
      else if (!channel || pluginChannelsError) state = "总开关：开启；当前会话实际状态未知（会话信息不可用）";
      else if (channel.denied) state = "当前会话实际状态：关闭（整体会话闸门已关闭）";
      else state = "当前会话实际状态：" + ((override ? override.allowed : pl.default_allowed) ? "开放" : "关闭") +
        (override ? "（单独设置）" : "（继承默认）");
      effective.textContent = pending ? "保存中… " + state : state;
    }
    async function save(suffix, body, retrySetup = false) {
      if (pending || pluginLoading) return;
      pending = true;
      pluginPending += 1;
      sync();
      syncPluginPageControls();
      try {
        const query = retrySetup ? "?enabled=true" : "";
        const result = await api("/api/plugins/" + encodeURIComponent(pl.name) + suffix + query, {
          method: suffix === "/toggle" ? "POST" : "PUT",
          ...(body === undefined ? {} : { body }),
        });
        if (!result || typeof result.enabled !== "boolean" || (suffix !== "/toggle" &&
            (typeof result.default_allowed !== "boolean" || !Array.isArray(result.overrides) ||
             !result.overrides.every((item) => item && typeof item.channel_key === "string" && typeof item.allowed === "boolean")))) {
          throw new Error("保存响应格式异常，请刷新确认策略");
        }
        pl.enabled = result.enabled;
        if (suffix === "/toggle" && pl.enabled) {
          pl.status = "ok";
          pl.error = null;
        }
        if (suffix !== "/toggle") {
          pl.default_allowed = result.default_allowed;
          pl.overrides = result.overrides;
        }
        toast("插件 " + pl.name + (retrySetup ? " 初始化成功" : " 策略已保存"));
        if (suffix === "/toggle") loadRuntimeAuxMetrics(runtimeMetricsEpoch);
      } catch (e) {
        toast("插件 " + pl.name + " 保存失败：" + reasonOf(e) + "。已恢复上次读取的设置，可刷新确认。", true);
      } finally {
        pending = false;
        pluginPending -= 1;
        sync();
        syncPluginPageControls();
      }
    }
    cb.addEventListener("change", () => save("/toggle"));
    retry.addEventListener("click", () => save("/toggle", undefined, true));
    defaults.addEventListener("change", () => save("/policy", { default_allowed: defaults.value === "true" }));
    sessions.addEventListener("change", () => save("/sessions", {
      channel_key: pluginSession,
      allowed: sessions.value === "inherit" ? null : sessions.value === "true",
    }));
    info.append(controls, effective);
    li.append(label, info);
    ul.appendChild(li);
    sync();
  });
}

async function loadPlugins() {
  if (pluginPending) return;
  if (pluginLoadPromise) return pluginLoadPromise;
  pluginLoading = true;
  syncPluginPageControls();
  $("#pluginList").querySelectorAll("input, select, button").forEach((control) => { control.disabled = true; });
  pluginLoadPromise = (async () => {
    const [plugins, channels] = await Promise.allSettled([api("/api/plugins"), api("/api/channels")]);
    if (plugins.status === "rejected") throw plugins.reason;
    if (!Array.isArray(plugins.value)) throw new Error("插件列表格式异常");
    pluginItems = plugins.value.map((pl) => Object.assign({}, pl, {
      enabled: Boolean(pl.enabled),
      default_allowed: pl.default_allowed !== false,
      overrides: Array.isArray(pl.overrides) ? pl.overrides : [],
    }));
    pluginChannelsError = channels.status === "rejected" ? reasonOf(channels.reason)
      : !Array.isArray(channels.value) ? "会话列表格式异常" : "";
    pluginChannels = pluginChannelsError ? [] : channels.value.filter((channel) =>
      channel && typeof channel.key === "string" && ["group", "private"].includes(channel.channel_type));
  })();
  try {
    await pluginLoadPromise;
  } finally {
    pluginLoading = false;
    pluginLoadPromise = null;
    renderPluginSessions();
    renderPlugins();
  }
}

$("#pluginSessionSelect").addEventListener("change", (event) => {
  if (pluginPending || pluginLoading) return;
  pluginSession = event.target.value;
  try { localStorage.setItem(PLUGIN_SESSION_KEY, pluginSession); } catch (e) { /* 本页内仍保留选择 */ }
  renderPluginSessions();
  renderPlugins();
});

$("#btnPluginsRefresh").addEventListener("click", () => {
  loadPlugins().catch((e) => toast(e.message, true));
});

/* ---------------- 审批页 ---------------- */

async function loadApprovals() {
  const status = $("#apprStatus").value;
  const list = await readPanelList($("#apprRows"), $("#apprEmpty"),
    "/api/approvals?limit=100" + (status ? "&status=" + encodeURIComponent(status) : ""));
  if (!list) return;
  const tbody = $("#apprRows");
  tbody.innerHTML = "";
  $("#apprEmpty").classList.toggle("hidden", list.length > 0);
  list.forEach((it) => {
    const tr = document.createElement("tr");
    const when = new Date(it.created_at * 1000).toLocaleString("zh-CN");
    const args = JSON.stringify(it.args || {});
    const dispatchText = { queued: "已批准，等待执行", claimed: "执行结果待确认", processed: it.result_text ? "已批准，执行结束" : "已批准，执行结果无法确认", blocked: "来源会话不可用，未执行", unknown: "执行结果未知" };
    const resultDelivery = { queued: "等待投递到来源会话", claimed: "结果投递待确认", sent: "结果已投递", unknown: "结果投递未获确认" };
    const statusText = (it.status === "approved" && dispatchText[it.dispatch_state]) ||
      { pending: "待审批", approved: "已批准", rejected: "已拒绝", timeout: "已超时" }[it.status] || it.status;
    const result = it.result_text ? "<details><summary>" + esc(resultDelivery[it.result_state]) + "</summary>" +
      "<pre style='white-space:pre-wrap;word-break:break-word;margin:4px 0'>" + esc(it.result_text) + "</pre></details>" : "";
    tr.innerHTML =
      "<td>" + esc(it.id) + "</td><td>" + esc(it.tool_name || "-") + (it.reason ? "<br><span class='muted'>" + esc(it.reason) + "</span>" : "") + "</td>" +
      "<td class='muted'><details><summary>" + esc(args.length > 60 ? args.slice(0, 60) + "…" : args) + "</summary><pre style='white-space:pre-wrap;word-break:break-all;margin:4px 0'>" + esc(JSON.stringify(it.args || {}, null, 2)) + "</pre></details></td>" +
      "<td class='muted'>" + esc(it.channel_key || "-") + "</td>" +
      "<td>" + esc(it.requester_name || it.requester_id || "-") + "</td>" +
      "<td class='muted'>" + esc(when) + "</td><td>" + esc(statusText) + result + "</td><td>";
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
    await api("/api/approvals/" + encodeURIComponent(id) + "/decide", { method: "POST", body: { action } });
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
  const box = $("#chatMessages");
  const scrollIfBottom = () => {
    if (box.scrollHeight - box.scrollTop - box.clientHeight < 96) {
      box.scrollTop = box.scrollHeight;
    }
  };
  let replied = false;
  try {
    const headers = { "Content-Type": "application/json" };
    if (token) headers["Authorization"] = "Bearer " + token;
    const resp = await fetch("/api/chat/stream", {
      method: "POST",
      headers,
      body: JSON.stringify({ text }),
    });
    if (resp.status === 401) {
      showLogin();
      const err = new Error("未授权，请先登录");
      err.unauthorized = true;
      throw err;
    }
    if (resp.status === 404 || !resp.body) {
      const r = await api("/api/chat/test", { method: "POST", body: { text } }, { timeoutMs: 0 });
      sending.textContent = r.reply || "（空回复）";
      replied = true;
    } else if (!resp.ok) {
      let detail = resp.status + " " + resp.statusText;
      try {
        const j = await resp.json();
        if (j && j.detail) detail = typeof j.detail === "string" ? j.detail : JSON.stringify(j.detail);
      } catch (_) {}
      throw new Error(detail);
    } else {
      const reader = resp.body.getReader();
      const decoder = new TextDecoder();
      let buf = "";
      let acc = "";
      let done = false;
      while (true) {
        const { value, done: streamDone } = await reader.read();
        if (streamDone) break;
        buf += decoder.decode(value, { stream: true });
        let nl;
        while ((nl = buf.indexOf("\n")) >= 0) {
          const raw = buf.slice(0, nl).trim();
          buf = buf.slice(nl + 1);
          if (!raw) continue;
          const ev = JSON.parse(raw);
          if (ev.type === "delta" && ev.text) {
            acc += ev.text;
            sending.textContent = acc;
            scrollIfBottom();
          } else if (ev.type === "status") {
            acc = "";
            sending.textContent = ev.text || "正在处理…";
            scrollIfBottom();
          } else if (ev.type === "replace") {
            acc = ev.text || "";
            sending.textContent = acc || "…";
            scrollIfBottom();
          } else if (ev.type === "done") {
            sending.textContent = (ev.reply !== undefined && ev.reply !== "" ? ev.reply : acc) || "（空回复）";
            scrollIfBottom();
            done = true;
            replied = true;
          } else if (ev.type === "error") {
            throw new Error(ev.detail || "流式回复失败");
          }
        }
      }
      if (!done) {
        sending.textContent = acc || "（空回复）";
        replied = Boolean(acc);
      }
    }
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
  if (e.isComposing || e.keyCode === 229) return;
  if (e.key === "Enter") sendChat();
});
$("#btnChatClear").addEventListener("click", () => {
  $("#chatMessages").innerHTML = CHAT_EMPTY_HTML;
});

/* ---------------- 会话记录页 ---------------- */

let historyChannel = "";
let historyCursor = null;
let historyTrashOpen = false;
let historyCanManage = false;
let historyTrashCursor = null;
let historyMessageRequest = null;
const historyWrites = new Map();

async function loadHistory() {
  const seq = ++historyListSeq;
  let r;
  try {
    r = await api("/api/channels");
  } catch (e) {
    if (seq !== historyListSeq) return;
    /* 会话列表读不到时保留已知计数，只在屏内说明失败 */
    const box = $("#historyChannels");
    if (box) box.innerHTML = readErrorHtml(reasonOf(e));
    return;
  }
  if (seq !== historyListSeq) return;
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
    div.dataset.key = c.key;
    const typeLabel = c.channel_type === "group" ? "群" : "私";
    const when = c.last_active
      ? new Date(c.last_active * 1000).toLocaleString("zh-CN", { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit" })
      : "";
    const name = document.createElement("button");
    name.type = "button";
    if (c.key === historyChannel) name.setAttribute("aria-current", "true");
    name.className = "channel-name";
    name.textContent = `[${typeLabel}] ${c.channel_id}`;
    const sub = document.createElement("span");
    sub.className = "hint";
    sub.textContent = `${c.msg_count} 条 · ${when}`;
    div.appendChild(name);
    div.appendChild(sub);
    if (c.platform !== "console") {
      /* 会话闸门：所有平台默认禁用，放行后 bot 才会回复（console 测试台不受控） */
      const gate = document.createElement("button");
      gate.type = "button";
      gate.className = "btn btn-sm channel-gate";
      gate.dataset.key = c.key;
      gate.textContent = c.denied ? "放行" : "禁用";
      gate.title = c.denied ? "当前不回复这个会话，点击放行" : "当前会回复这个会话，点击禁用";
      gate.addEventListener("click", async (e) => {
        e.stopPropagation();
        gate.disabled = true;
        try {
          await api("/api/channels/permission", { method: "PUT", body: { key: c.key, denied: !c.denied } });
          toast(c.denied ? "已放行" : "已禁用");
          await loadHistory();
        } catch (err) {
          gate.disabled = false;
          toast(err.message, true);
        }
      });
      div.appendChild(gate);
    }
    div.addEventListener("click", () => selectHistoryChannel(c.key));
    box.appendChild(div);
  }
}

const HISTORY_ORIGIN_LABELS = new Map([
  ["reminder", "定时提醒"], ["approval", "审批结果"], ["plugin", "插件"], ["proactive", "主动联系"],
]);

function historyBubble(m, { channel = "", trash = false, canManage = false } = {}) {
  const div = document.createElement("div");
  div.className = "bubble " + (m.role === "assistant" ? "bot" : "user");
  const meta = document.createElement("div");
  meta.className = "meta";
  const who = m.role === "assistant" ? "bot" : (m.sender_name || "用户");
  const when = m.ts ? new Date(m.ts * 1000).toLocaleString("zh-CN") : "";
  const origin = m.role === "assistant" ? HISTORY_ORIGIN_LABELS.get(m.origin) : null;
  const restored = m.restored_at ? "已恢复，仅供查看" : "";
  const deleted = trash && m.deleted_at ? "回收于 " + fmtTime(m.deleted_at) : "";
  const recalled = trash && m.recalled_at ? "平台已撤回" : "";
  meta.textContent = [who, origin, when, restored, deleted, recalled].filter(Boolean).join(" · ");
  div.appendChild(meta);
  const body = document.createElement("div");
  const segments = Array.isArray(m.segments) ? m.segments : [];
  body.textContent = m.content || "";
  if (!body.textContent && !segments.some((segment) => segment.type !== "text")) {
    body.textContent = "[空消息]";
  }
  if (body.textContent) div.appendChild(body);
  renderSegments(div, segments, { skipText: true });
  if (canManage && m.id) addHistoryActions(div, channel, m.id, trash);
  return div;
}

function addHistoryActions(bubble, channel, id, trash) {
  const actions = document.createElement("div");
  actions.className = "row history-actions";
  const pending = historyWrites.get(JSON.stringify([channel, id]));
  for (const [action, label] of trash ? [["restore", "恢复"], ["purge", "永久删除"]] : [["trash", "移入回收站"]]) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "btn btn-sm";
    button.textContent = label;
    if (pending) {
      pending.add(button);
      button.disabled = true;
    }
    button.addEventListener("click", () => writeHistoryTrash(channel, id, action, actions));
    actions.appendChild(button);
  }
  bubble.appendChild(actions);
}

async function writeHistoryTrash(channel, id, action, actions) {
  const key = JSON.stringify([channel, id]);
  if (channel !== historyChannel || !historyCanManage || historyWrites.has(key)) return;
  if (action === "trash" && !await uiConfirm("将这条消息移入回收站？由它整理出的经历和记忆会被清理。恢复原文后仅供查看。", { title: "移入回收站", okText: "移入回收站" })) return;
  const pending = new Set(actions.querySelectorAll("button"));
  historyWrites.set(key, pending);
  for (const button of pending) button.disabled = true;
  try {
    if (action === "purge") {
      if (!await runForget(channel, [id])) return;
    } else {
      const path = action === "restore" ? "/api/message-trash/restore" : "/api/message-trash";
      const result = await api(path, { method: "POST", body: { channel_key: channel, message_ids: [id] } });
      if (!result?.messages) toast("没有匹配的消息，请刷新核对。", true);
      else toast(action === "restore" ? "已恢复原文，仅供会话记录查看。" : "已移入回收站并清理派生内容。");
    }
    if (historyChannel === channel) await Promise.all([loadHistory(), loadHistoryMessages(false)]);
  } catch (e) {
    toast(reasonOf(e), true);
  } finally {
    historyWrites.delete(key);
    for (const button of pending) button.disabled = false;
  }
}

function syncHistoryTrashToggle() {
  const toggle = $("#btnHistoryTrash");
  toggle.textContent = historyTrashOpen ? "返回会话记录" : "查看回收站";
  toggle.classList.toggle("hidden", !historyTrashOpen && !historyCanManage);
  $("#btnCompactionRecovery").classList.toggle("hidden", !historyChannel || historyTrashOpen);
}

async function loadHistoryMessages(older) {
  const channel = historyChannel;
  const more = $("#btnHistoryMore");
  const trash = historyTrashOpen;
  const cursor = trash ? historyTrashCursor : historyCursor;
  if (!channel || (older && (more.disabled || !cursor))) return;
  historyMessageRequest?.abort();
  const request = new AbortController();
  historyMessageRequest = request;
  const isCurrent = () => historyMessageRequest === request && channel === historyChannel && trash === historyTrashOpen;
  const qs = new URLSearchParams({ channel_key: channel });
  if (!trash) qs.set("limit", "50");
  if (older) {
    if (trash) {
      qs.set("before_deleted_at", cursor.before_deleted_at);
      qs.set("before_id", cursor.before_id);
    } else {
      qs.set("before_ts", String(cursor.ts));
      qs.set("before_id", cursor.id);
    }
  }
  const box = $("#historyMessages");
  if (!older) {
    historyCursor = null;
    historyTrashCursor = null;
    box.innerHTML = trash ? '<p class="hint">正在读取回收站…</p>' : '<p class="hint">正在读取消息…</p>';
    more.classList.add("hidden");
  }
  more.disabled = true;
  try {
    const path = trash ? "/api/message-trash?" : "/api/messages?";
    const r = await api(path + qs.toString(), { signal: request.signal }, { background: true });
    if (!isCurrent()) return;
    historyCanManage = r.can_manage === true;
    syncHistoryTrashToggle();
    const items = (r.items || []).slice();
    if (!trash) items.reverse(); // 消息接口倒序 → 渲染正序；回收站保留删除时间倒序
    const frag = document.createDocumentFragment();
    items.forEach((m) => frag.appendChild(historyBubble(m, { channel, trash, canManage: historyCanManage })));
    if (older) {
      if (trash) box.appendChild(frag);
      else {
        const prevHeight = box.scrollHeight;
        box.insertBefore(frag, box.firstChild);
        box.scrollTop = box.scrollHeight - prevHeight;
      }
    } else if (items.length) {
      box.replaceChildren(frag);
      box.scrollTop = trash ? 0 : box.scrollHeight;
    } else {
      box.innerHTML = trash ? '<p class="empty-state">该通道的回收站为空。</p>' :
        '<div class="screen-empty">' +
        '<p class="se-main">该通道暂无消息</p>' +
        '<p class="se-next">换个通道看看，或回到「测试对话」说一句。</p>' +
        "</div>";
    }
    if (trash) historyTrashCursor = r.next_cursor || null;
    else historyCursor = items.length ? { ts: items[0].ts, id: items[0].id } : null;
    more.textContent = trash ? "加载更多" : "加载更早";
    more.classList.toggle("hidden", !r.has_more || !(trash ? historyTrashCursor : historyCursor));
  } catch (e) {
    if (!isCurrent()) return;
    if (e.unauthorized) {
      historyCanManage = false;
      syncHistoryTrashToggle();
      showLogin();
    }
    if (older) toast(readFailed(reasonOf(e)), true);
    else box.innerHTML = readErrorHtml(reasonOf(e));
  } finally {
    if (isCurrent()) {
      historyMessageRequest = null;
      more.disabled = false;
    }
  }
}

async function selectHistoryChannel(key) {
  historyChannel = key;
  historyTrashOpen = false;
  historyCanManage = false;
  syncHistoryTrashToggle();
  $$("#historyChannels .channel-item").forEach((item) => {
    const active = item.dataset.key === key;
    item.classList.toggle("active", active);
    const button = item.querySelector(".channel-name");
    if (active) button.setAttribute("aria-current", "true");
    else button.removeAttribute("aria-current");
  });
  return loadHistoryMessages(false);
}

$("#btnCompactionRecovery").addEventListener("click", async () => {
  const channelKey = historyChannel;
  if (!channelKey) return;
  const button = $("#btnCompactionRecovery");
  const path = "/api/history/compaction/recovery";
  button.disabled = true;
  try {
    const plan = await api(path, { method: "POST", body: { channel_key: channelKey } });
    if (channelKey !== historyChannel) return;
    if (plan.oversized) {
      toast("最早的一段对话超出安全压缩上限，原始消息已保留。", true);
      return;
    }
    if (!plan.blocked || plan.active <= plan.budget) {
      toast("当前会话无需恢复上下文压缩。");
      return;
    }
    if (!await uiConfirm(`当前会话有 ${plan.blocked} 条消息曾尝试压缩。使用当前模型重试一次？原始消息会保留。`, { title: "恢复上下文压缩", okText: "重试压缩" })) return;
    const result = await api(path, { method: "POST", body: { channel_key: channelKey, preview_token: plan.preview_token } });
    if (channelKey === historyChannel) toast(`已压缩 ${result.archived} 条历史，原始消息已保留。`);
  } catch (e) {
    if (channelKey === historyChannel) toast(reasonOf(e), true);
  } finally {
    button.disabled = false;
  }
});

$("#btnHistoryRefresh").addEventListener("click", () => {
  loadHistory();
  if (historyChannel) loadHistoryMessages(false);
});
$("#btnHistoryMore").addEventListener("click", () => loadHistoryMessages(true));
$("#btnHistoryTrash").addEventListener("click", () => {
  if (!historyChannel || (!historyCanManage && !historyTrashOpen)) return;
  historyTrashOpen = !historyTrashOpen;
  syncHistoryTrashToggle();
  loadHistoryMessages(false);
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

const _TRUSTED_CHAT_IMAGE_HOSTS = new Set([
  "multimedia.nt.qq.com.cn",
  "multimedia.nt.qq.com",
  "gchat.qpic.cn",
  "c2cpicdw.qpic.cn",
  "qlogo.cn",
  "q1.qlogo.cn",
  "q2.qlogo.cn",
  "q3.qlogo.cn",
  "q4.qlogo.cn",
]);

function isTrustedChatImageUrl(href) {
  try {
    const parsed = new URL(href);
    if (parsed.origin === window.location.origin) return true;
    return parsed.protocol === "https:" && _TRUSTED_CHAT_IMAGE_HOSTS.has(parsed.hostname.toLowerCase());
  } catch {
    return false;
  }
}

function chatImage(raw) {
  const url = safeHttpUrl(raw);
  if (!url) return document.createTextNode("[图片]");
  const link = document.createElement("a");
  link.href = url;
  link.target = "_blank";
  link.rel = "noopener noreferrer";
  if (!isTrustedChatImageUrl(url)) {
    link.textContent = "[打开外部图片]";
    return link;
  }
  const image = document.createElement("img");
  image.className = "hist-img";
  image.alt = "图片";
  image.loading = "lazy";
  image.referrerPolicy = "no-referrer";
  image.addEventListener("error", () => { link.textContent = "[图片无法显示]"; }, { once: true });
  image.src = url;
  link.appendChild(image);
  return link;
}

function safeHttpUrl(raw) {
  if (typeof raw !== "string") return "";
  try {
    const url = new URL(raw);
    return url.protocol === "http:" || url.protocol === "https:" ? url.href : "";
  } catch {
    return "";
  }
}

function safeTaskUrl(raw) {
  if (typeof raw !== "string" || !raw.trim()) return "";
  try {
    const url = new URL(raw.trim());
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
  openModalLayer($("#taskEditModal"), $("#taskEditTitle"));
}

function closeTaskEdit() {
  closeModalLayer($("#taskEditModal"));
  editingTask = null;
}

async function saveTaskEdit() {
  const btn = $("#btnTaskEditSave");
  if (!editingTask || btn?.disabled) return;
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
  if (btn) btn.disabled = true;
  try {
    await api("/api/tasks/" + encodeURIComponent(taskId), { method: "PATCH", body });
    toast("已保存 " + taskId);
    closeTaskEdit();
    await loadTasks();
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function loadTasks() {
  const params = new URLSearchParams();
  const status = $("#taskStatusFilter").value;
  const q = $("#taskSearch").value.trim();
  if (status) params.set("status", status);
  if (q) params.set("q", q);
  params.set("include_cancelled", "true");
  taskCache.clear();
  $("#taskStats").textContent = "";
  const data = await readPanelList($("#taskRows"), $("#taskEmpty"), "/api/tasks?" + params.toString());
  if (!data) return;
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
  if (!await uiConfirm("确定删除任务 " + taskId + "？", { title: "删除任务", okText: "删除" })) return;
  await api("/api/tasks/" + encodeURIComponent(taskId), { method: "DELETE" });
  toast("已删除 " + taskId);
  await loadTasks();
}

let taskCreating = false;

async function createTask() {
  const btn = $("#btnTaskCreate");
  if (taskCreating || btn?.disabled) return;
  const title = $("#taskNewTitle").value.trim();
  if (!title) { toast("请填写任务标题", true); return; }
  taskCreating = true;
  if (btn) btn.disabled = true;
  try {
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
  } finally {
    taskCreating = false;
    if (btn) btn.disabled = false;
  }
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
  const modal = modalLayers.at(-1)?.modal;
  if (!modal) return;
  if (e.key === "Escape") {
    e.preventDefault();
    if (modal.id === "loginModal") hideLogin();
    else closeTaskEdit();
  } else if (e.key === "Tab") {
    const controls = [...modal.querySelectorAll("button, input, textarea, select, a[href]")]
      .filter(el => !el.disabled && el.getClientRects().length);
    const edge = e.shiftKey ? controls[0] : controls.at(-1);
    if (document.activeElement === edge) {
      e.preventDefault();
      (e.shiftKey ? controls.at(-1) : controls[0]).focus();
    }
  }
});
$("#btnTaskRefresh").addEventListener("click", () => loadTasks().catch((e) => toast(e.message, true)));
$("#btnTaskFilter").addEventListener("click", () => loadTasks().catch((e) => toast(e.message, true)));
$("#taskSearch").addEventListener("keydown", (e) => {
  if (e.isComposing || e.keyCode === 229) return;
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

let logSeq = 0;
let logPending = false;
let logRenderedKind = null;
let logReadTime = "";
let logAuthorizationBlocked = false;

function stopLogPolling() {
  logPoller?.stop();
  logPoller = null;
}

function markLogsUnauthorized() {
  logAuthorizationBlocked = true;
  stopLogPolling();
  const badge = $("#connStatus");
  badge.textContent = "未授权";
  badge.classList.add("error");
}

async function loadLogs({ background = false, signal = AbortSignal.timeout(10000) } = {}) {
  if (background && logPending) return;
  const seq = ++logSeq;
  const kind = logKind;
  const isCurrent = () => seq === logSeq && kind === logKind && currentTab === "logs";
  const url = kind === "chat" ? "/api/logs/chat" : "/api/logs";
  const content = $("#logContent");
  const state = $("#logState");
  if (!background && logRenderedKind !== kind) state.textContent = "正在读取日志…";
  logPending = true;
  try {
    const r = await api(url + "?lines=200", { signal }, { background: true });
    if (!isCurrent() || signal.aborted) return;
    if (typeof r?.lines !== "string") throw new Error("服务器返回了无效的日志内容");
    content.textContent = r.lines || "（暂无日志）";
    logRenderedKind = kind;
    logReadTime = new Date().toLocaleTimeString("zh-CN", { hour12: false });
    state.textContent = "";
    if (logAuthorizationBlocked) {
      logAuthorizationBlocked = false;
      const badge = $("#connStatus");
      badge.textContent = "已连接";
      badge.classList.remove("error");
    }
    if (!background && !logPoller) refreshLogTimer();
  } catch (e) {
    const timedOut = signal.reason?.name === "TimeoutError";
    if (!isCurrent() || (signal.aborted && !timedOut)) return;
    const reason = timedOut ? "请求超时" : reasonOf(e);
    state.textContent = logRenderedKind === kind
      ? `${background ? "自动刷新失败" : "刷新失败"}：${reason}（显示 ${logReadTime} 读取的日志）`
      : readFailed(reason);
    if (e?.unauthorized) {
      if (background) throw e;
      markLogsUnauthorized();
      showLogin();
    } else if (!background) {
      toast(readFailed(reason), true);
    }
  } finally {
    if (seq === logSeq) logPending = false;
  }
}

function refreshLogTimer(immediate = false) {
  stopLogPolling();
  if (currentTab !== "logs" || document.hidden || !$("#logAuto").checked || logAuthorizationBlocked) return;
  logPoller = startPoller({
    intervalMs: 5000,
    immediate,
    fn: (signal) => loadLogs({ background: true, signal }),
    onUnauthorized: markLogsUnauthorized,
  });
}

$("#logTabs").addEventListener("click", (e) => {
  const btn = e.target.closest(".seg-btn");
  if (!btn) return;
  if (logKind !== btn.dataset.kind) {
    logRenderedKind = null;
    $("#logContent").textContent = "";
  }
  logKind = btn.dataset.kind;
  $$("#logTabs .seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
  refreshLogTimer();
  loadLogs();
});

$("#logAuto").addEventListener("change", () => refreshLogTimer());
$("#btnLogsRefresh").addEventListener("click", () => loadLogs());
document.addEventListener("visibilitychange", () => {
  if (currentTab === "logs") refreshLogTimer(true);
});

/* ---------------- 登录弹窗 ---------------- */

function showLogin() {
  openModalLayer($("#loginModal"), $("#loginToken"));
}

function hideLogin() {
  closeModalLayer($("#loginModal"));
  $("#loginToken").value = "";
}

document.addEventListener("bh:desktop-mode", () => {
  try {
    if (tokenFromStorage) {
      token = "";
      tokenFromStorage = false;
    }
    localStorage.removeItem(TOKEN_KEY);
  } catch (_) {}
});

$("#btnLoginOk").addEventListener("click", () => {
  const t = $("#loginToken").value.trim();
  const isDesktop = Boolean(window.__BH_DESKTOP_MODE__ || (window.pywebview && window.pywebview.api));
  // 桌面端允许未绑定设备在会话内存内手动输入令牌认证，但绝不明文落盘到 localStorage（已绑定设备由 PanelProxy 强制覆盖 Authorization）
  token = t;
  tokenFromStorage = false;
  if (!isDesktop) {
    if (t) {
      localStorage.setItem(TOKEN_KEY, t);
      tokenFromStorage = true;
    } else {
      localStorage.removeItem(TOKEN_KEY);
    }
  } else {
    try { localStorage.removeItem(TOKEN_KEY); } catch (_) {}
  }
  hideLogin();
  toast(token ? "已保存令牌" : "已清除令牌（免鉴权模式）");
  try {
    document.dispatchEvent(new CustomEvent("bh:authchanged", { detail: { hasToken: Boolean(token) } }));
  } catch (_) {}
  switchTab(currentTab);
});

$("#btnLoginCancel").addEventListener("click", hideLogin);
$("#loginToken").addEventListener("keydown", (e) => {
  if (e.isComposing || e.keyCode === 229) return;
  if (e.key === "Enter") $("#btnLoginOk").click();
});
$("#btnLogin").addEventListener("click", showLogin);

/* 横向表格滚动保留本地手势，避免导航控制器把它解释成翻页。 */
function bindTableScroll(region) {
  const canScroll = () => region.scrollWidth > region.clientWidth;
  region.addEventListener("wheel", (e) => {
    if (canScroll() && (Math.abs(e.deltaX) > Math.abs(e.deltaY) * 1.2 || e.shiftKey)) e.stopPropagation();
  }, { passive: true });
  region.addEventListener("pointerdown", (e) => {
    if (canScroll()) e.stopPropagation();
  });
  region.addEventListener("keydown", (e) => {
    if (canScroll() && (e.key === "ArrowLeft" || e.key === "ArrowRight")) e.stopPropagation();
  });
}
$$('.table-scroll').forEach(bindTableScroll);

/* ---------------- QQ 管理（以机器人身份直接管理 QQ） ---------------- */

const QQ_FACE_EMOJI = { 4: "😏", 5: "😢", 6: "☺️", 8: "😴", 9: "😭", 11: "😠", 12: "😜", 13: "😁", 14: "🙂", 15: "😞", 16: "😎" };
let qqChats = [];
let qqCurrent = null; // {type, id, name}
let qqEarliestSeq = 0;
let qqHistorySeq = 0;
let qqChatListSeq = 0;
let qqRequestListSeq = 0;
const qqRequestWrites = new Map();
let qqSending = false;
let qqDraftVersion = 0;
const qqPendingImages = []; // base64（不含 data: 前缀）
const qqPendingFaces = []; // QQ 小黄脸 id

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
    if (r?.ok) {
      toast("账号形象已更新");
      $("#qqNickname").value = "";
      $("#qqSignature").value = "";
      $("#qqOnlineStatus").value = "";
      $("#qqAvatar").value = "";
    } else {
      const failed = Object.entries(r?.results || {}).filter(([, v]) => !v).map(([k]) => k);
      toast(failed.length ? "部分失败：" + failed.join("、") : "结果未知，请刷新核对", true);
    }
  } catch (e) {
    toast(e.message, true);
  }
}
$("#btnQqAccountSave").addEventListener("click", () => saveQqAccount().catch((e) => toast(e.message, true)));

/* ---- 好友 / 群申请 ---- */

async function loadQqRequests() {
  const seq = ++qqRequestListSeq;
  const hint = $("#qqReqHint");
  const list = $("#qqReqList");
  hint.textContent = "加载中…";
  list.innerHTML = "";
  try {
    const r = await api("/api/qq/requests");
    if (seq !== qqRequestListSeq) return;
    const reqs = r.requests || [];
    if (!reqs.length) {
      hint.textContent = "";
      list.innerHTML = '<p class="empty-state">暂无申请记录</p>';
      return;
    }
    hint.textContent = `共 ${reqs.length} 条申请记录。`;
    reqs.forEach(renderQqRequest);
  } catch (e) {
    if (seq === qqRequestListSeq) hint.textContent = "加载失败：" + e.message;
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
    const no = document.createElement("button");
    no.className = "btn";
    no.textContent = "拒绝";
    const buttons = [ok, no];
    const pending = qqRequestWrites.get(req.flag);
    if (pending) {
      for (const button of buttons) {
        button.disabled = true;
        pending.add(button);
      }
    }
    ok.onclick = () => handleQqRequest(req, true, buttons);
    no.onclick = () => handleQqRequest(req, false, buttons);
    row.appendChild(ok);
    row.appendChild(no);
    item.appendChild(row);
  }
  list.appendChild(item);
}

async function handleQqRequest(req, approve, buttons) {
  if (qqRequestWrites.has(req.flag)) return;
  let remark = "";
  let reason = "";
  if (approve && req.kind === "friend") {
    const value = await uiPrompt("备注（可留空）：", { title: "同意好友申请", placeholder: "可选备注" });
    if (value === null) return;
    remark = value.trim();
  }
  if (!approve && req.kind === "group") {
    const value = await uiPrompt("拒绝理由（可留空）：", { title: "拒绝入群/邀请", placeholder: "可选拒绝理由" });
    if (value === null) return;
    reason = value.trim();
  }
  const pending = new Set(buttons);
  qqRequestWrites.set(req.flag, pending);
  for (const button of pending) button.disabled = true;
  try {
    await api("/api/qq/requests/handle", {
      method: "POST",
      body: { kind: req.kind, flag: req.flag, sub_type: req.sub_type || "", approve, remark, reason },
    });
    toast(approve ? "已同意" : "已拒绝");
    await loadQqRequests();
  } catch (e) {
    toast("处理失败：" + e.message, true);
  } finally {
    qqRequestWrites.delete(req.flag);
    for (const button of pending) button.disabled = false;
  }
}

/* ---- 会话聊天 ---- */

async function loadQqChatList() {
  const seq = ++qqChatListSeq;
  const list = $("#qqChatList");
  list.innerHTML = "";
  try {
    const r = await api("/api/qq/chats");
    if (seq !== qqChatListSeq) return;
    qqChats = r.chats || [];
    renderQqChatList();
  } catch (e) {
    if (seq === qqChatListSeq) list.textContent = "加载失败：" + e.message;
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
    const name = document.createElement("button");
    name.type = "button";
    if (item.classList.contains("active")) name.setAttribute("aria-current", "true");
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
        const r = await api(`/api/qq/chats/${encodeURIComponent(chat.type)}/${encodeURIComponent(chat.id)}/permission`, {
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
      const restoreFocus = document.activeElement === name;
      selectQqChat(chat);
      if (restoreFocus) list.querySelector(".active .channel-name")?.focus({ preventScroll: true });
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
  const switching = !qqCurrent || qqCurrent.type !== chat.type || qqCurrent.id !== chat.id;
  qqCurrent = chat;
  if (switching) {
    /* 切换会话递增草稿代次并清空待发图片与表情，防止异步读取/发送完成时误串发或误清另一会话草稿 */
    qqDraftVersion += 1;
    qqPendingImages.length = 0;
    qqPendingFaces.length = 0;
    updateQqPendingHint();
  }
  $("#qqChatTitle").textContent = (chat.type === "group" ? "群聊：" : "私聊：") + chat.name;
  renderQqChatList();
  await loadQqHistory(false);
}

async function loadQqHistory(older) {
  const chat = qqCurrent;
  const more = $("#btnQqHistoryMore");
  if (!chat || (older && (more.disabled || !qqEarliestSeq))) return;
  const seq = ++qqHistorySeq;
  const isCurrent = () => seq === qqHistorySeq && chat === qqCurrent;
  const box = $("#qqChatMessages");
  const qs = older ? `?before_seq=${qqEarliestSeq}` : "";
  if (!older) {
    qqEarliestSeq = 0;
    box.innerHTML = '<p class="hint">正在读取消息…</p>';
    more.classList.add("hidden");
  }
  more.disabled = true;
  try {
    const r = await api(`/api/qq/chats/${encodeURIComponent(chat.type)}/${encodeURIComponent(chat.id)}/history${qs}`, {}, { background: true });
    if (!isCurrent()) return;
    // NapCat 返回顺序不按新旧保证（实测旧→新），统一按 seq 升序排列；翻页锚点取最旧一条
    const msgs = (r.messages || [])
      .slice()
      .sort((a, b) => (a.message_seq || a.time || 0) - (b.message_seq || b.time || 0));
    const frag = document.createDocumentFragment();
    msgs.forEach((m) => frag.appendChild(buildQqBubble(m)));
    if (older) {
      box.insertBefore(frag, box.firstChild);
    } else {
      box.replaceChildren(frag);
      box.scrollTop = box.scrollHeight;
    }
    if (msgs.length && msgs[0].message_seq) qqEarliestSeq = msgs[0].message_seq;
    more.classList.toggle("hidden", !msgs.length || !qqEarliestSeq);
  } catch (e) {
    if (!isCurrent()) return;
    if (e.unauthorized) showLogin();
    if (older) toast(readFailed(reasonOf(e)), true);
    else box.innerHTML = readErrorHtml(reasonOf(e));
  } finally {
    if (isCurrent()) more.disabled = false;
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
  renderSegments(b, m.segments || []);
  return b;
}

function renderSegments(container, segments, { skipText = false } = {}) {
  segments.forEach((seg) => {
    if (seg.type === "text") {
      if (!skipText) container.appendChild(document.createTextNode(seg.text));
    } else if (seg.type === "image") {
      container.appendChild(chatImage(seg.url));
    } else if (seg.type === "face") {
      container.appendChild(document.createTextNode(QQ_FACE_EMOJI[seg.id] || `[表情${seg.id}]`));
    } else if (seg.type === "at") {
      container.appendChild(document.createTextNode(`@${seg.qq} `));
    } else if (seg.type === "reply") {
      const r = document.createElement("div");
      r.className = "hint";
      r.textContent = "↩ 回复了一条消息";
      container.appendChild(r);
    } else {
      container.appendChild(document.createTextNode(seg.label || "[?]"));
    }
  });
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
  const targetAtPick = qqCurrent;
  const draftVerAtPick = qqDraftVersion;
  const reader = new FileReader();
  reader.onload = () => {
    if (draftVerAtPick !== qqDraftVersion || qqCurrent !== targetAtPick) return;
    qqPendingImages.push(String(reader.result).split(",")[1] || "");
    updateQqPendingHint();
  };
  reader.readAsDataURL(file);
});

async function sendQqMessage() {
  if (qqSending) return;
  const target = qqCurrent;
  const draftVer = qqDraftVersion;
  if (!target) {
    toast("先选择左侧会话", true);
    return;
  }
  const input = $("#qqChatText");
  const draft = input.value;
  const text = draft.trim();
  if (!text && !qqPendingImages.length && !qqPendingFaces.length) return;
  const body = { text, images: qqPendingImages.slice(), faces: qqPendingFaces.slice() };
  const btn = $("#btnQqChatSend");
  qqSending = true;
  btn.disabled = true;
  try {
    const result = await api(`/api/qq/chats/${encodeURIComponent(target.type)}/${encodeURIComponent(target.id)}/send`, {
      method: "POST",
      body,
    });
    if (result?.ok !== true) throw new Error("发送结果未确认");
  } catch (e) {
    const unknown = e?.status == null || e.status >= 500;
    toast(unknown ? "发送结果未知，请先查看聊天记录再决定是否重发" : "发送失败：" + e.message, true);
    return;
  } finally {
    qqSending = false;
    btn.disabled = false;
  }
  if (draftVer === qqDraftVersion && qqCurrent === target) {
    if (input.value === draft) input.value = "";
    qqPendingImages.splice(0, body.images.length);
    qqPendingFaces.splice(0, body.faces.length);
    updateQqPendingHint();
    await loadQqHistory(false);
  }
}

$("#btnQqChatSend").addEventListener("click", sendQqMessage);
$("#qqChatText").addEventListener("keydown", (e) => {
  if (e.isComposing || e.keyCode === 229) return;
  if (e.key === "Enter") sendQqMessage();
});

$("#btnQqAdminRefresh").addEventListener("click", () => {
  loadQqAdmin().catch((e) => toast("刷新失败：" + e.message, true));
});

/* 模块化扩展桥接（供 panel-extensions.js 等拆出模块复用基础能力，避免继续膨胀 app.js） */
window.BHPanel = {
  api,
  toast,
  esc,
  fmtTime,
  reasonOf,
  readErrorHtml,
  uiConfirm,
  switchTab,
  getToken: () => token,
  getCurrentTab: () => currentTab,
};
