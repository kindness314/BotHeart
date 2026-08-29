"use strict";

/* BotHeart 管理面板前端 —— 原生 JS + fetch，无构建、无外部 CDN */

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
    throw new Error(detail);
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

function setVal(id, v) {
  const el = $("#" + id);
  if (!el) return;
  if (el.type === "checkbox") el.checked = Boolean(v);
  else el.value = v == null ? "" : String(v);
}

function splitList(s) {
  return String(s || "").split(/[，,]/).map((x) => x.trim()).filter(Boolean);
}

/* ---------------- Tab 切换 ---------------- */

let currentTab = "status";
let logTimer = null;

function switchTab(name) {
  currentTab = name;
  $$("#tabbar .tab").forEach((b) => b.classList.toggle("active", b.dataset.tab === name));
  $$(".page").forEach((p) => p.classList.toggle("hidden", p.id !== "page-" + name));
  if (name === "logs") refreshLogTimer();
  else clearInterval(logTimer);
  const loader = TAB_LOADERS[name];
  if (loader) loader().catch((e) => toast("加载失败：" + e.message, true));
  if (name === "chat") $("#chatText").focus();
}

const TAB_LOADERS = {
  status: loadStatus,
  settings: loadSettings,
  persona: loadPersona,
  memories: loadMemories,
  persons: loadPersons,
  plugins: loadPlugins,
  approvals: loadApprovals,
  chat: async () => {},
  qq: loadQQ,
  logs: loadLogs,
};

$("#tabbar").addEventListener("click", (e) => {
  const btn = e.target.closest(".tab");
  if (btn) switchTab(btn.dataset.tab);
});

/* ---------------- 状态页 ---------------- */

async function loadStatus() {
  const st = await api("/api/status");
  const s = st.services || {};
  const cards = [
    {
      title: "LLM",
      items: [
        ["模式", s.llm && s.llm.mock ? "演示模式（mock）" : "真实调用"],
        ["模型", (s.llm && s.llm.model) || "-"],
        ["接口", (s.llm && s.llm.base_url) || "-"],
      ],
    },
    {
      title: "NapCat（QQ）",
      items: [
        ["连接", s.napcat && s.napcat.connected ? "已连接" : "未连接"],
        ["地址", (s.napcat && s.napcat.ws_url) || "-"],
      ],
    },
    {
      title: "向量记忆（Qdrant）",
      items: [
        ["可用", s.qdrant && s.qdrant.available ? "可用" : "不可用（降级为纯 SQLite）"],
      ],
    },
    {
      title: "代码沙箱",
      items: [
        ["开关", s.sandbox && s.sandbox.enabled ? "已开启" : "已关闭"],
        ["可用", s.sandbox && s.sandbox.available ? "可用" : "不可用"],
      ],
    },
    {
      title: "主动对话",
      items: [
        ["开关", s.initiator && s.initiator.enabled ? "已开启" : "已关闭"],
      ],
    },
  ];
  const grid = $("#statusGrid");
  grid.innerHTML = "";
  for (const c of cards) {
    const card = document.createElement("div");
    card.className = "card status-card";
    let html = "<h3>" + esc(c.title) + "</h3><table class='kv'>";
    for (const pair of c.items) {
      html += "<tr><td>" + esc(pair[0]) + "</td><td>" + esc(pair[1]) + "</td></tr>";
    }
    html += "</table>";
    card.innerHTML = html;
    grid.appendChild(card);
  }
  const d = st.data || {};
  const warn = d.db_size_mb > 100 ? " <span class='badge badge-warn'>库体较大</span>" : "";
  $("#statusExtra").innerHTML =
    "<h3>概览</h3><p>版本 <code>" + esc(st.version || "-") +
    "</code> ｜ 当前人设：" + esc(st.persona_name || "（未设置）") + "</p>" +
    (d.db_size_mb !== undefined
      ? "<p>数据库 <code>" + esc(String(d.db_size_mb)) + " MB</code>" + warn +
        " ｜ 记忆 <code>" + esc(String(d.memories || 0)) + "</code> 条" +
        " ｜ 已归档消息 <code>" + esc(String(d.archived_messages || 0)) + "</code> 条"
      : "");
  const badge = $("#connStatus");
  badge.textContent = "已连接";
  badge.classList.remove("error");
}
$("#btnRefreshStatus").addEventListener("click", () => {
  loadStatus().catch((e) => toast(e.message, true));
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
  napcat_ws_url: "setNapcatWsUrl",
  napcat_token: "setNapcatToken",
  napcat_qq: "setNapcatQq",
  initiator_enabled: "setInitiatorEnabled",
  initiator_interval_min: "setInitiatorInterval",
  initiator_max_per_day: "setInitiatorMaxPerDay",
  initiator_wake_hour: "setWakeHour",
  initiator_sleep_hour: "setSleepHour",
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

function fillProviderSelect() {
  const sel = $("#setLlmProvider");
  LLM_PROVIDERS.forEach((p) => {
    const opt = document.createElement("option");
    opt.value = p.id;
    opt.textContent = p.label;
    sel.appendChild(opt);
  });
  const dl = $("#modelList");
  dl.innerHTML = "";
  LLM_PROVIDERS.forEach((p) => {
    p.models.forEach((m) => {
      const op = document.createElement("option");
      op.value = m;
      dl.appendChild(op);
    });
  });
}

function applyProvider(id) {
  const p = LLM_PROVIDERS.find((x) => x.id === id);
  if (!p) return;
  setVal("setLlmBaseUrl", p.base_url);
  setVal("setLlmChatModel", p.models[0] || "");
  setVal("setLlmThinkModel", p.models[1] || p.models[0] || "");
  if (p.embed) setVal("setLlmEmbedModel", p.embed);
}

$("#setLlmProvider").addEventListener("change", (e) => {
  applyProvider(e.target.value);
});

// 初始化供应商下拉（script 位于 body 末尾，DOM 已就绪）
fillProviderSelect();

async function loadSettings() {
  const s = await api("/api/settings");
  settingsSnapshot = s;
  for (const key in SET_FIELD_IDS) setVal(SET_FIELD_IDS[key], s[key]);
  // 按当前 base_url 自动选中供应商（匹配不到保持「自定义」）
  const matched = LLM_PROVIDERS.find((p) => p.base_url === s.llm_base_url);
  setVal("setLlmProvider", matched ? matched.id : "");
  await renderSettingsStatus();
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
  $("#descLlm").textContent = llmOk
    ? "模型 " + (llm.model || "-") + "，已配置真实 API Key"
    : "未配置 API Key，回复为演示内容（保存后可测试）";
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

/* ---------------- QQ 接入页 ---------------- */

async function loadQQ() {
  try {
    const st = await api("/api/status");
    const nap = (st.services || {}).napcat || {};
    const badge = $("#qqBadge");
    const hint = $("#qqHint");
    if (nap.connected) {
      badge.textContent = "已连接";
      badge.className = "badge badge-ok";
      hint.textContent = "BotHeart 已通过 WebSocket 连接 NapCat";
    } else {
      badge.textContent = "未连接";
      badge.className = "badge badge-err";
      hint.textContent = "请先在下方 NapCat WebUI 扫码登录 QQ，连接会自动建立";
    }
  } catch (e) {
    /* 状态接口失败时保持「检测中」 */
  }
}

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
  const rows = await api("/api/memories?" + qs.toString());
  const tbody = $("#memRows");
  tbody.innerHTML = "";
  const kindNames = { core: "核心", episodic: "事件", semantic: "语义" };
  rows.forEach((m) => {
    const tr = document.createElement("tr");
    const statusMark = m.status && m.status !== "active" ? " <span class='muted'>（" + esc(m.status) + "）</span>" : "";
    tr.innerHTML =
      "<td class='mem-content'>" + esc(m.content) + statusMark + "</td>" +
      "<td>" + esc(kindNames[m.kind] || m.kind) + "</td>" +
      "<td>" + (m.subject ? esc(m.subject) : "—") + "</td>" +
      "<td>" + esc(Number(m.importance || 0).toFixed(2)) + "</td>" +
      "<td class='mem-src'>" + esc(srcText(m)) + "</td>" +
      "<td>" + esc(fmtTime(m.created_at)) + "</td>" +
      "<td>" + esc(m.person_id) + "</td>" +
      "<td><button class='btn btn-danger btn-sm' type='button'>删除</button></td>";
    tr.querySelector("button").addEventListener("click", async () => {
      try {
        await api("/api/memories/" + encodeURIComponent(m.id), { method: "DELETE" });
        toast("已删除");
        loadMemories().catch(() => {});
      } catch (e) {
        toast(e.message, true);
      }
    });
    tbody.appendChild(tr);
  });
  $("#memEmpty").classList.toggle("hidden", rows.length > 0);
}

$("#btnMemoryQuery").addEventListener("click", () => {
  loadMemories().catch((e) => toast(e.message, true));
});
$("#btnMemoryRefresh").addEventListener("click", () => {
  loadMemories().catch((e) => toast(e.message, true));
});

/* ---------------- 人物页 ---------------- */

async function loadPersons() {
  const persons = await api("/api/persons");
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
      "<div class='row bind-row'>" +
      "<select class='bind-platform'>" +
      "<option value='qq'>QQ</option>" +
      "<option value='discord'>Discord</option>" +
      "<option value='telegram'>Telegram</option>" +
      "</select>" +
      "<input type='text' class='bind-eid' placeholder='外部 ID'>" +
      "<input type='text' class='bind-name' placeholder='显示名（可选）'>" +
      "<button class='btn btn-sm' type='button'>绑定</button>" +
      "</div>";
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
    ul.innerHTML = "<li class='muted'>暂无插件</li>";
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
      "<td>" + it.id + "</td><td>" + (it.tool_name || "-") + "</td>" +
      "<td class='muted'>" + (args.length > 40 ? args.slice(0, 40) + "…" : args) + "</td>" +
      "<td class='muted'>" + (it.channel_key || "-") + "</td>" +
      "<td>" + (it.requester_name || it.requester_id || "-") + "</td>" +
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

function appendChat(role, text) {
  const box = $("#chatMessages");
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
  if (!text) return;
  appendChat("user", text);
  input.value = "";
  input.disabled = true;
  const sending = appendChat("bot", "…");
  try {
    const r = await api("/api/chat/test", { method: "POST", body: { text } });
    sending.textContent = r.reply || "（空回复）";
  } catch (e) {
    sending.textContent = "（调用失败：" + e.message + "）";
  } finally {
    input.disabled = false;
    input.focus();
  }
}

$("#btnChatSend").addEventListener("click", sendChat);
$("#chatText").addEventListener("keydown", (e) => {
  if (e.key === "Enter") sendChat();
});
$("#btnChatClear").addEventListener("click", () => {
  $("#chatMessages").innerHTML = "";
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
  setTimeout(() => $("#loginToken").focus(), 50);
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

(function init() {
  loadStatus().catch((e) => {
    if (!e.unauthorized) {
      const badge = $("#connStatus");
      badge.textContent = "连接失败：" + e.message;
      badge.classList.add("error");
    }
  });
})();
