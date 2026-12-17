"use strict";

/* AgentMeter 本机 AI Agent 监控面板（轻量仪表盘 + 7 档时间窗快捷切换 + 分工具明细）。
 * - 串行 setTimeout 10s 静默轮询（切后台或切页自动暂停）
 * - 纯 DOM textContent 渲染（无 innerHTML 拼接）
 */
(function () {
  const H = window.BH || window.BotHeartExt;
  if (!H) return;
  const $ = (id) => document.getElementById(id);

  const myAuthGen = H.authGen();
  let disposed = false;
  let pollTimer = null;
  let inFlight = false;
  let toggling = false;
  let alertsEnabled = false;
  let selectedWindow = "today";
  let lastData = null;

  if (typeof H.onResourceChanged === "function") {
    const offRes = H.onResourceChanged(() => {
      if (alive() && !document.hidden) refresh({ silent: true });
    });
    H.registerCleanup(offRes);
  }

  const WINDOWS = [
    ["today", "今日"],
    ["5m", "5分钟"],
    ["1h", "1小时"],
    ["24h", "24小时"],
    ["7d", "7天"],
    ["30d", "30天"],
    ["all", "全部"],
  ];

  function alive() {
    return !disposed && H.authGen() === myAuthGen && Boolean($("amStatusBody"));
  }

  function schedulePoll() {
    if (pollTimer) { clearTimeout(pollTimer); pollTimer = null; }
    if (!alive() || document.hidden || H.getCurrentTab() !== "status") return;
    pollTimer = setTimeout(async () => {
      pollTimer = null;
      if (!alive() || document.hidden || H.getCurrentTab() !== "status") return;
      await refresh({ silent: true });
      schedulePoll();
    }, 10000);
  }

  function onVis() {
    if (document.hidden) {
      if (pollTimer) { clearTimeout(pollTimer); pollTimer = null; }
    } else if (alive() && H.getCurrentTab() === "status") {
      refresh({ silent: true }).then(schedulePoll);
    }
  }
  document.addEventListener("visibilitychange", onVis);

  H.registerCleanup(() => {
    disposed = true;
    if (pollTimer) { clearTimeout(pollTimer); pollTimer = null; }
    document.removeEventListener("visibilitychange", onVis);
    lastData = null;
  });

  function updateAlertBtn() {
    const btn = $("btnAmToggleAlerts");
    if (!btn) return;
    btn.textContent = alertsEnabled ? "异常提醒：开" : "异常提醒：关";
    btn.className = "btn btn-sm" + (alertsEnabled ? " btn-primary" : "");
    btn.disabled = toggling;
  }

  function fmtTok(val) {
    if (val == null || typeof val === "boolean") return "—";
    const n = Number(val);
    if (!Number.isFinite(n)) return "—";
    if (n >= 1e9) return (n / 1e9).toFixed(2) + "B";
    if (n >= 1e6) return (n / 1e6).toFixed(2) + "M";
    if (n >= 1e3) return (n / 1e3).toFixed(1) + "K";
    return String(Math.trunc(n));
  }

  function makeTile(label, value, accent) {
    const tile = document.createElement("div");
    tile.style.cssText =
      "padding:10px 12px;border-radius:10px;border:1px solid var(--border);" +
      "background:var(--surface-2,rgba(255,255,255,0.03));display:flex;flex-direction:column;gap:4px;";
    if (accent === "danger") tile.style.borderColor = "var(--danger,#ff5b5b)";
    if (accent === "warn") tile.style.borderColor = "var(--warn,#ffb020)";
    if (accent === "good") tile.style.borderColor = "var(--ok,#4ffaa5)";
    const vEl = document.createElement("div");
    vEl.style.cssText = "font-size:18px;font-weight:700;font-variant-numeric:tabular-nums;";
    vEl.textContent = String(value);
    const lEl = document.createElement("div");
    lEl.className = "hint";
    lEl.style.cssText = "font-size:12px;margin:0;";
    lEl.textContent = String(label);
    tile.appendChild(vEl);
    tile.appendChild(lEl);
    return tile;
  }

  function renderView(data) {
    const box = $("amStatusBody");
    const toolsBox = $("amToolsBody");
    if (!box) return;
    box.textContent = "";
    if (toolsBox) {
      toolsBox.textContent = "";
      toolsBox.style.display = "grid";
      toolsBox.style.gap = "6px";
    }
    if (!data.configured) {
      const p = document.createElement("p");
      p.className = "hint";
      p.textContent = "尚未配置 AgentMeter 连接，请先在设置中完成本机监控服务配置。";
      box.appendChild(p);
      return;
    }
    if (!data.reachable) {
      const p = document.createElement("p");
      p.className = "hint";
      p.textContent = "当前离线或不可达：" + (data.error || "电脑未开机或隧道未连接");
      box.appendChild(p);
      return;
    }

    const v = data.view || {};
    const t = v.today || {};
    const lv = v.live || {};
    const periods = v.periods || {};
    if ((selectedWindow === "7d" || selectedWindow === "30d" || selectedWindow === "all") && !periods[selectedWindow]) {
      selectedWindow = "today";
    }

    const healthMap = {
      failed: "存在失败会话",
      waiting: "有会话等待确认",
      active: "运行中",
      idle: "空闲",
    };
    const speedTxt = lv.output_per_second != null ? (String(lv.output_per_second) + " tok/s") : "—";

    // 时间窗口快捷切换条
    const switcher = document.createElement("div");
    switcher.style.cssText = "display:flex;flex-wrap:wrap;gap:6px;margin-bottom:10px;";
    for (const [key, label] of WINDOWS) {
      if ((key === "7d" || key === "30d" || key === "all") && !periods[key]) continue;
      const b = document.createElement("button");
      b.type = "button";
      b.className = "btn btn-sm" + (selectedWindow === key ? " btn-primary" : "");
      b.textContent = label;
      b.addEventListener("click", () => {
        selectedWindow = key;
        renderView(data);
      });
      switcher.appendChild(b);
    }
    box.appendChild(switcher);

    const head = document.createElement("p");
    head.className = "hint";
    head.style.margin = "0 0 8px";
    head.textContent =
      "会话状态：" + (healthMap[v.health] || v.status || "未知") +
      " ｜ 今日 " + String(Number(t.sessions || 0)) + " 会话 · " +
      String(Number(t.requests || 0)) + " 次请求 · 报错 " + String(Number(t.errors || 0));
    box.appendChild(head);

    const grid = document.createElement("div");
    grid.style.cssText = "display:grid;grid-template-columns:repeat(auto-fit,minmax(120px,1fr));gap:8px;";
    grid.appendChild(makeTile("活跃会话", Number(t.active || 0), Number(t.active || 0) > 0 ? "good" : ""));
    grid.appendChild(makeTile("等待确认", Number(t.waiting || 0), Number(t.waiting || 0) > 0 ? "warn" : ""));
    grid.appendChild(makeTile("失败会话", Number(t.failed || 0), Number(t.failed || 0) > 0 ? "danger" : ""));

    let toolRows = Array.isArray(v.tools) ? v.tools : [];
    let isPeriodMode = false;

    if (periods[selectedWindow]) {
      const p = periods[selectedWindow];
      const wlbl = selectedWindow === "7d" ? "7天" : (selectedWindow === "30d" ? "30天" : "全部");
      grid.appendChild(makeTile(wlbl + "用量", p.total_fmt || "—", ""));
      grid.appendChild(makeTile(wlbl + "请求", Number(p.requests || 0), ""));
      grid.appendChild(makeTile(wlbl + "报错", Number(p.errors || 0), Number(p.errors || 0) > 0 ? "danger" : ""));
      toolRows = Array.isArray(p.tools) ? p.tools : [];
      isPeriodMode = true;
    } else if (selectedWindow === "5m") {
      grid.appendChild(makeTile("近 5 分钟", lv.tokens_5m_fmt || "—", ""));
      grid.appendChild(makeTile("5m 输出", lv.output_5m_fmt || "—", ""));
      grid.appendChild(makeTile("实时速率", speedTxt, ""));
    } else if (selectedWindow === "1h") {
      grid.appendChild(makeTile("近 1 小时", lv.tokens_1h_fmt || "—", ""));
      grid.appendChild(makeTile("近 5 分钟", lv.tokens_5m_fmt || "—", ""));
      grid.appendChild(makeTile("实时速率", speedTxt, ""));
    } else if (selectedWindow === "24h") {
      grid.appendChild(makeTile("近 24 小时", lv.tokens_24h_fmt || "—", ""));
      grid.appendChild(makeTile("今日用量", t.total_fmt || "—", ""));
      grid.appendChild(makeTile("近 1 小时", lv.tokens_1h_fmt || "—", ""));
    } else {
      grid.appendChild(makeTile("今日用量", t.total_fmt || "—", ""));
      grid.appendChild(makeTile("近 5 分钟", lv.tokens_5m_fmt || "—", ""));
      grid.appendChild(makeTile("实时速率", speedTxt, ""));
    }
    box.appendChild(grid);

    if (toolsBox && toolRows.length) {
      for (const item of toolRows.slice(0, 8)) {
        const row = document.createElement("div");
        row.style.cssText =
          "display:flex;justify-content:space-between;align-items:center;gap:8px;padding:6px 10px;" +
          "border-radius:8px;border:1px solid var(--border);font-size:13px;";
        const left = document.createElement("strong");
        left.textContent = String(item.tool);
        const mid = document.createElement("span");
        mid.className = "hint";
        mid.style.cssText = "flex:1;font-variant-numeric:tabular-nums;";
        mid.textContent =
          (item.total_fmt || fmtTok(item.total)) + " · " + String(Number(item.requests || 0)) + " 次" +
          (item.errors ? (" · 报错 " + String(Number(item.errors))) : "");
        const right = document.createElement("span");
        right.className = "badge";
        if (isPeriodMode) {
          right.textContent = String(Number(item.sessions || 0)) + " 会话";
        } else {
          const flags = [];
          if (item.failed) flags.push("失败 " + item.failed);
          if (item.waiting) flags.push("等待 " + item.waiting);
          if (item.active) flags.push("活跃 " + item.active);
          right.textContent = flags.length ? flags.join(" / ") : "空闲";
        }
        row.appendChild(left);
        row.appendChild(mid);
        row.appendChild(right);
        toolsBox.appendChild(row);
      }
    }
  }

  async function refresh(opts) {
    if (inFlight || !alive()) return;
    const silent = Boolean(opts && opts.silent);
    inFlight = true;
    const box = $("amStatusBody");
    if (!silent && box && !box.dataset.loaded) box.textContent = "正在读取本机 AgentMeter 状态…";
    try {
      const data = await H.api("/api/ext/agentmeter/status");
      if (!alive()) return;
      box.dataset.loaded = "1";
      lastData = data;
      if (typeof data.alerts_enabled === "boolean") {
        alertsEnabled = data.alerts_enabled;
        updateAlertBtn();
      }
      renderView(data);
    } catch (e) {
      if (!alive() || silent) return;
      box.textContent = "读取 AgentMeter 状态失败：" + H.reasonOf(e);
    } finally {
      inFlight = false;
    }
  }

  async function toggleAlerts() {
    if (toggling || !alive()) return;
    toggling = true;
    updateAlertBtn();
    try {
      const next = !alertsEnabled;
      const res = await H.api("/api/ext/agentmeter/alerts", {
        method: "POST",
        body: { enabled: next },
      });
      if (!alive()) return;
      alertsEnabled = Boolean(res.alerts_enabled);
      H.toast(res.message || (alertsEnabled ? "已开启 AgentMeter 异常/等待提醒" : "已关闭 AgentMeter 异常/等待提醒"));
    } catch (e) {
      if (alive()) H.toast("切换提醒失败：" + H.reasonOf(e), true);
    } finally {
      toggling = false;
      updateAlertBtn();
    }
  }

  $("btnAmRefresh")?.addEventListener("click", () => refresh({ silent: false }));
  $("btnAmToggleAlerts")?.addEventListener("click", toggleAlerts);

  refresh({ silent: false }).then(schedulePoll);
})();
