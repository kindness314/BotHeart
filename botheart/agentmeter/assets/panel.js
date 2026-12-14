"use strict";

/* AgentMeter 本机 AI Agent 监控面板（通过 BotHeart 通用扩展槽动态加载）。
 * - 串行 setTimeout 10s 静默轮询（切后台或切页自动暂停）
 * - 纯 DOM textContent 渲染（无 innerHTML 拼接）
 * - 支持一键开关可选 QQ 异常/等待提醒（三端同步）
 */
(function () {
  const H = window.BotHeartExt;
  if (!H) return;
  const $ = (id) => document.getElementById(id);

  const myAuthGen = H.authGen();
  let disposed = false;
  let pollTimer = null;
  let inFlight = false;
  let toggling = false;
  let alertsEnabled = false;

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
  });

  function updateAlertBtn() {
    const btn = $("btnAmToggleAlerts");
    if (!btn) return;
    btn.textContent = alertsEnabled ? "异常提醒：开" : "异常提醒：关";
    btn.className = "btn btn-sm" + (alertsEnabled ? " btn-primary" : "");
    btn.disabled = toggling;
  }

  async function refresh(opts) {
    if (inFlight || !alive()) return;
    const silent = Boolean(opts && opts.silent);
    inFlight = true;
    const box = $("amStatusBody");
    const toolsBox = $("amToolsBody");
    if (!silent && box && !box.dataset.loaded) box.textContent = "正在读取本机 AgentMeter 状态…";
    try {
      const data = await H.api("/api/ext/agentmeter/status");
      if (!alive()) return;
      box.dataset.loaded = "1";
      box.textContent = "";
      if (toolsBox) toolsBox.textContent = "";

      if (typeof data.alerts_enabled === "boolean") {
        alertsEnabled = data.alerts_enabled;
        updateAlertBtn();
      }

      if (!data.configured) {
        const p = document.createElement("p");
        p.className = "hint";
        p.textContent = "尚未配置 AgentMeter 连接（BOTHEART_AGENTMETER_ENDPOINT / TOKEN）。";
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
      const healthMap = {
        failed: "存在失败会话",
        waiting: "有会话等待确认",
        active: "运行中",
        idle: "空闲",
      };
      const speedTxt = lv.output_per_second != null ? (String(lv.output_per_second) + " tok/s") : "—";

      const p1 = document.createElement("p");
      p1.style.margin = "0 0 4px";
      p1.textContent =
        "状态：" + (healthMap[v.health] || v.status || "未知") +
        " ｜ 活跃 " + String(Number(t.active || 0)) +
        " ｜ 等待确认 " + String(Number(t.waiting || 0)) +
        " ｜ 失败 " + String(Number(t.failed || 0)) +
        " ｜ 今日会话 " + String(Number(t.sessions || 0));
      box.appendChild(p1);

      const p2 = document.createElement("p");
      p2.className = "hint";
      p2.style.margin = "0";
      p2.textContent =
        "今日用量：" + String(t.total_fmt || "—") + " tokens（" + String(Number(t.requests || 0)) +
        " 次请求，报错 " + String(Number(t.errors || 0)) +
        "）｜ 近 5 分钟：" + String(lv.tokens_5m_fmt || "—") +
        " ｜ 输出速率：" + speedTxt +
        " ｜ 近 1h：" + String(lv.tokens_1h_fmt || "—");
      box.appendChild(p2);

      const tools = Array.isArray(v.tools) ? v.tools : [];
      if (toolsBox && tools.length) {
        for (const item of tools.slice(0, 8)) {
          const badge = document.createElement("span");
          badge.className = "badge";
          badge.style.padding = "4px 8px";
          const flags = [];
          if (item.active) flags.push("活" + item.active);
          if (item.waiting) flags.push("等" + item.waiting);
          if (item.failed) flags.push("败" + item.failed);
          badge.textContent =
            String(item.tool) + " · " + String(Number(item.requests || 0)) + "次" +
            (flags.length ? (" [" + flags.join("/") + "]") : "");
          toolsBox.appendChild(badge);
        }
      }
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
