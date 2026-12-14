"use strict";

/* BotHeart 面板模块化扩展域（D7）：
 * - SelfEvolution 自我演进状态与里程碑登记
 * - 已配对伴侣设备查看与单独撤销
 * - 运维健康（QQBot / NapCat）与服务端备份 / SQLite 快照下载
 * - 人设修订提案审批（批准 / 驳回，409 冲突自动刷新且不重试写）
 */
(function () {
  function P() { return window.BHPanel; }
  const $ = (sel) => document.querySelector(sel);

  let evoSeq = 0;
  let devSeq = 0;
  let opsSeq = 0;
  let revSeq = 0;

  async function loadEvolution() {
    const box = $("#extEvoBody");
    if (!box || !P()) return;
    const seq = ++evoSeq;
    box.innerHTML = "<p class='hint'>正在读取自我演进状态…</p>";
    try {
      const data = await P().api("/api/evolution");
      if (seq !== evoSeq) return;
      const fluency = data.fluency || {};
      const growth = data.growth || {};
      const milestones = Array.isArray(data.recent_milestones) ? data.recent_milestones : [];
      const felt = String(data.felt || "").trim();
      const rateText = fluency.rate_24h != null && Number.isFinite(Number(fluency.rate_24h))
        ? (Number(fluency.rate_24h) * 100).toFixed(1) + "%"
        : "—";
      const ok24 = fluency.ok_24h != null ? Number(fluency.ok_24h) : null;
      const fail24 = fluency.fail_24h != null ? Number(fluency.fail_24h) : null;
      const sampleText = ok24 != null && fail24 != null ? `${ok24} 成功 / ${fail24} 失败` : "—";
      const statsHtml =
        "<div class='row' style='gap:16px;flex-wrap:wrap;margin-bottom:8px;'>" +
        "<span>24h 顺畅率：<b>" + P().esc(rateText) + "</b></span>" +
        "<span>24h 样本：<b>" + P().esc(sampleText) + "</b></span>" +
        "<span>生效成长认识：<b>" + P().esc(growth.active_growth_traits != null ? growth.active_growth_traits : "—") + "</b></span>" +
        "<span>已采纳阅读回应：<b>" + P().esc(growth.adopted_reflections != null ? growth.adopted_reflections : "—") + "</b></span>" +
        "</div>";
      const feltHtml = felt ? "<p class='hint' style='white-space:pre-line;margin-bottom:8px;'>" + P().esc(felt) + "</p>" : "";
      const listHtml = milestones.length
        ? "<ul style='margin:0;padding-left:18px;display:grid;gap:6px;'>" +
          milestones.slice(0, 8).map((m) => {
            if (typeof m === "string") {
              return "<li>" + P().esc(m) + "</li>";
            }
            return "<li><span class='badge'>" + P().esc(m.category || "upgrade") + "</span> " +
              P().esc(m.summary || "") +
              (m.created_at ? " <span class='hint'>(" + P().esc(P().fmtTime(m.created_at)) + ")</span>" : "") + "</li>";
          }).join("") + "</ul>"
        : "<p class='hint'>还没有登记过成长里程碑。</p>";
      box.innerHTML = statsHtml + feltHtml + listHtml;
    } catch (e) {
      if (seq !== evoSeq) return;
      box.innerHTML = P().readErrorHtml(P().reasonOf(e));
    }
  }

  async function addMilestone() {
    if (!P()) return;
    const input = $("#extEvoSummary");
    const cat = $("#extEvoCategory");
    const btn = $("#btnExtEvoAdd");
    const summary = (input?.value || "").trim();
    if (!summary) {
      P().toast("请先输入里程碑内容", true);
      return;
    }
    btn.disabled = true;
    try {
      await P().api("/api/evolution/milestones", {
        method: "POST",
        body: { summary, category: cat?.value || "upgrade" },
      });
      input.value = "";
      P().toast("成长里程碑已登记");
      await loadEvolution();
    } catch (e) {
      P().toast("登记失败：" + P().reasonOf(e), true);
    } finally {
      btn.disabled = false;
    }
  }

  async function loadDevices() {
    const box = $("#extDevBody");
    if (!box || !P()) return;
    const seq = ++devSeq;
    box.innerHTML = "<p class='hint'>正在读取配对设备…</p>";
    try {
      const data = await P().api("/api/companion/devices");
      if (seq !== devSeq) return;
      const list = Array.isArray(data.devices) ? data.devices : [];
      if (!list.length) {
        box.innerHTML = "<p class='hint'>当前没有已配对的伴侣设备。</p>";
        return;
      }
      box.innerHTML = list.map((d) =>
        "<div class='row' style='justify-content:space-between;padding:8px 0;border-bottom:1px solid var(--line);gap:10px;flex-wrap:wrap;'>" +
        "<div><b>" + P().esc(d.label || d.id || "伴侣设备") + "</b>" +
        " <span class='hint'>(" + P().esc(d.platform || "") + ":" + P().esc(d.account || "") + ")</span>" +
        "<div class='hint'>配对：" + P().esc(P().fmtTime(d.created_at)) + " · 最近活跃：" + P().esc(P().fmtTime(d.last_seen_at)) + "</div></div>" +
        "<button type='button' class='btn btn-sm' data-revoke-device='" + P().esc(d.id) + "'>撤销授权</button>" +
        "</div>"
      ).join("");
      box.querySelectorAll("[data-revoke-device]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const id = btn.getAttribute("data-revoke-device");
          const ok = await P().uiConfirm("确定撤销该伴侣设备的授权吗？撤销后手机端需重新配对。", {
            title: "撤销伴侣设备",
            okText: "撤销授权",
          });
          if (!ok) return;
          btn.disabled = true;
          try {
            await P().api("/api/companion/devices/" + encodeURIComponent(id), { method: "DELETE" });
            P().toast("设备授权已撤销");
            await loadDevices();
          } catch (e) {
            P().toast("撤销失败：" + P().reasonOf(e), true);
            btn.disabled = false;
          }
        });
      });
    } catch (e) {
      if (seq !== devSeq) return;
      box.innerHTML = P().readErrorHtml(P().reasonOf(e));
    }
  }

  async function loadOps() {
    const box = $("#extOpsBody");
    if (!box || !P()) return;
    const seq = ++opsSeq;
    box.innerHTML = "<p class='hint'>正在读取适配器与备份状态…</p>";
    const [qqbotRes, napcatRes] = await Promise.allSettled([
      P().api("/api/qqbot/status"),
      P().api("/api/napcat/status"),
    ]);
    if (seq !== opsSeq) return;
    const parts = [];
    if (qqbotRes.status === "fulfilled") {
      const q = qqbotRes.value || {};
      const state = q.connected ? "在线" : (q.enabled === false ? "未启用" : "未连接");
      parts.push("<div><b>QQ 官方 Bot</b>：" + P().esc(state) + (q.bot_name ? "（" + P().esc(q.bot_name) + "）" : "") + "</div>");
    } else {
      parts.push("<div class='error-state'>QQ 官方 Bot：读取失败（" + P().esc(P().reasonOf(qqbotRes.reason)) + "）</div>");
    }
    if (napcatRes.status === "fulfilled") {
      const n = napcatRes.value || {};
      const state = n.connected || n.running ? "运行中" : "未运行/未启用";
      parts.push("<div><b>NapCat</b>：" + P().esc(state) + "</div>");
    } else {
      parts.push("<div class='error-state'>NapCat：读取失败（" + P().esc(P().reasonOf(napcatRes.reason)) + "）</div>");
    }
    box.innerHTML = "<div style='display:grid;gap:6px;'>" + parts.join("") + "</div>";
  }

  async function triggerServerBackup() {
    if (!P()) return;
    const btn = $("#btnExtBackupNow");
    btn.disabled = true;
    try {
      const res = await P().api("/api/backup", { method: "POST" });
      P().toast("服务端备份完成" + (res?.path ? "：" + res.path : ""));
    } catch (e) {
      P().toast("服务端备份失败：" + P().reasonOf(e), true);
    } finally {
      btn.disabled = false;
    }
  }

  async function downloadSqliteSnapshot() {
    if (!P()) return;
    const btn = $("#btnExtSqliteDownload");
    btn.disabled = true;
    try {
      const headers = {};
      const tok = P().getToken();
      if (tok) headers["Authorization"] = "Bearer " + tok;
      const resp = await fetch("/api/export/sqlite", { headers });
      if (!resp.ok) throw new Error("HTTP " + resp.status);
      const blob = await resp.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = "botheart-snapshot-" + new Date().toISOString().slice(0, 10) + ".db";
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
      P().toast("已开始下载 SQLite 快照");
    } catch (e) {
      P().toast("下载失败：" + P().reasonOf(e), true);
    } finally {
      btn.disabled = false;
    }
  }

  async function reloadQqbot() {
    if (!P()) return;
    const ok = await P().uiConfirm("确定重载 QQ 官方 Bot 连接吗？重连期间消息会有短暂中断。", {
      title: "重载 QQBot",
      okText: "立即重载",
    });
    if (!ok) return;
    const btn = $("#btnExtQqbotReload");
    btn.disabled = true;
    try {
      await P().api("/api/qqbot/reload", { method: "POST" });
      P().toast("QQBot 已触发重载");
      await loadOps();
    } catch (e) {
      P().toast("重载失败：" + P().reasonOf(e), true);
    } finally {
      btn.disabled = false;
    }
  }

  async function loadPersonaRevisions() {
    const box = $("#extRevBody");
    if (!box || !P()) return;
    const seq = ++revSeq;
    box.innerHTML = "<p class='hint'>正在读取人设修订记录…</p>";
    try {
      const data = await P().api("/api/persona/revisions?limit=15");
      if (seq !== revSeq) return;
      const items = Array.isArray(data.items) ? data.items : [];
      if (!items.length) {
        box.innerHTML = "<p class='hint'>暂无人设修订提案。</p>";
        return;
      }
      const statusText = { pending: "待审", approved: "已生效", rejected: "已驳回", archived: "已归档" };
      box.innerHTML = items.map((item) => {
        const pending = item.status === "pending";
        const revNum = item.revision;
        const hasRev = revNum !== undefined && revNum !== null && Number.isFinite(Number(revNum));
        const actions = pending
          ? "<div class='row' style='gap:8px;'>" +
            "<button type='button' class='btn btn-primary btn-sm' data-rev-act='approved' data-rev-id='" + P().esc(item.id) + "' data-rev-exp='" + (hasRev ? P().esc(revNum) : "") + "'" + (hasRev ? "" : " disabled") + ">批准生效</button>" +
            "<button type='button' class='btn btn-sm' data-rev-act='rejected' data-rev-id='" + P().esc(item.id) + "' data-rev-exp='" + (hasRev ? P().esc(revNum) : "") + "'" + (hasRev ? "" : " disabled") + ">驳回</button>" +
            "</div>"
          : "";
        return "<div style='padding:10px 0;border-bottom:1px solid var(--line);'>" +
          "<div class='row' style='justify-content:space-between;gap:8px;flex-wrap:wrap;'>" +
          "<div><span class='badge'>" + P().esc(statusText[item.status] || item.status) + "</span> " +
          "<b>" + P().esc(item.author || "unknown") + "</b>" +
          (hasRev ? " <span class='hint'>v" + P().esc(revNum) + "</span>" : "") +
          " <span class='hint'>" + P().esc(P().fmtTime(item.created_at)) + "</span></div>" +
          actions + "</div>" +
          (item.note ? "<p class='hint' style='margin:6px 0 0;'>" + P().esc(item.note) + "</p>" : "") +
          (item.content ? "<details style='margin-top:6px;'><summary class='hint'>查看修订 YAML</summary><pre style='max-height:200px;overflow:auto;font-size:12px;'>" + P().esc(item.content) + "</pre></details>" : "") +
          "</div>";
      }).join("");

      box.querySelectorAll("[data-rev-act]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const act = btn.getAttribute("data-rev-act");
          const id = btn.getAttribute("data-rev-id");
          const expRaw = btn.getAttribute("data-rev-exp");
          if (expRaw === null || expRaw === "" || !Number.isFinite(Number(expRaw))) {
            P().toast("缺少版本号，已刷新列表，请核对后再试", true);
            await loadPersonaRevisions();
            return;
          }
          const ok = await P().uiConfirm(
            act === "approved" ? "确认批准此版人设修订并立即生效？" : "确认驳回此版人设修订？",
            { title: act === "approved" ? "批准人设修订" : "驳回人设修订", okText: act === "approved" ? "批准生效" : "确认驳回" }
          );
          if (!ok) return;
          btn.disabled = true;
          try {
            const body = { status: act, note: "", expected_revision: Number(expRaw) };
            await P().api("/api/persona/revisions/" + encodeURIComponent(id) + "/decide", { method: "POST", body });
            P().toast(act === "approved" ? "人设修订已生效" : "已驳回人设修订");
            await loadPersonaRevisions();
          } catch (e) {
            if (e?.status === 409) {
              P().toast("版本已变化（409 冲突），已刷新列表，请核对后再操作", true);
              await loadPersonaRevisions();
            } else {
              P().toast("操作失败：" + P().reasonOf(e), true);
              btn.disabled = false;
            }
          }
        });
      });
    } catch (e) {
      if (seq !== revSeq) return;
      box.innerHTML = P().readErrorHtml(P().reasonOf(e));
    }
  }

  let extPanelsSeq = 0;
  let extAuthGen = 0;
  let extConsoleUrl = "";
  const extCleanups = [];

  function runExtCleanups() {
    while (extCleanups.length) {
      const fn = extCleanups.pop();
      try { if (typeof fn === "function") fn(); } catch (_) {}
    }
  }

  function closeExtensionConsole() {
    const modal = $("#extConsoleModal");
    const frame = $("#extConsoleFrame");
    if (frame) frame.src = "about:blank";
    if (modal) modal.classList.add("hidden");
    extConsoleUrl = "";
  }

  async function openExtensionConsole(extId, title) {
    try {
      const data = await P().api("/api/extensions/" + encodeURIComponent(extId) + "/console-session", { method: "POST" });
      const url = String(data?.url || "");
      if (!url) {
        P().toast("扩展未返回控制台地址", true);
        return;
      }
      if (data.external) {
        if (window.pywebview?.api?.open_external_url) {
          const r = await window.pywebview.api.open_external_url(url);
          if (r && r.ok === false) P().toast("无法打开外部控制台：" + (r.error || ""), true);
          return;
        }
        window.open(url, "_blank", "noopener,noreferrer");
        return;
      }
      extConsoleUrl = url;
      const modal = $("#extConsoleModal");
      const frame = $("#extConsoleFrame");
      const heading = $("#extConsoleTitle");
      if (heading) heading.textContent = title || "扩展控制台";
      if (frame) frame.src = url;
      if (modal) modal.classList.remove("hidden");
    } catch (e) {
      P().toast("打开控制台失败：" + P().reasonOf(e), true);
    }
  }

  async function loadExtensionPanels() {
    const host = $("#extPanelsHost");
    if (!host) return;
    const seq = ++extPanelsSeq;
    const gen = extAuthGen;
    try {
      const data = await P().api("/api/extensions/panels");
      if (seq !== extPanelsSeq || gen !== extAuthGen) return;
      const panels = Array.isArray(data?.panels) ? data.panels : [];
      runExtCleanups();
      host.innerHTML = "";
      if (!panels.length) {
        host.hidden = true;
        return;
      }
      host.hidden = false;
      host.style.display = "grid";
      host.style.gap = "16px";
      window.BotHeartExt = {
        api: (...a) => P().api(...a),
        esc: (v) => P().esc(v),
        toast: (m, isErr) => P().toast(m, isErr),
        uiConfirm: (m, opts) => P().uiConfirm(m, opts),
        reasonOf: (e) => P().reasonOf(e),
        getToken: () => P().getToken(),
        getCurrentTab: () => P().getCurrentTab(),
        authGen: () => extAuthGen,
        openConsole: (id, title) => openExtensionConsole(id, title),
        registerCleanup: (fn) => { if (typeof fn === "function") extCleanups.push(fn); },
      };
      for (const p of panels) {
        const wrap = document.createElement("div");
        wrap.className = "card rv seen";
        wrap.dataset.extPanelId = String(p.id || "");
        wrap.innerHTML = String(p.html || "");
        host.appendChild(wrap);
        if (p.script_url) {
          try {
            const token = P().getToken();
            const hdr = token ? { Authorization: "Bearer " + token } : {};
            const resp = await fetch(String(p.script_url), { headers: hdr, cache: "no-store" });
            if (!resp.ok || seq !== extPanelsSeq || gen !== extAuthGen) continue;
            const code = await resp.text();
            const blobUrl = URL.createObjectURL(new Blob([code], { type: "text/javascript" }));
            const s = document.createElement("script");
            s.src = blobUrl;
            s.onload = () => URL.revokeObjectURL(blobUrl);
            s.onerror = () => URL.revokeObjectURL(blobUrl);
            host.appendChild(s);
          } catch (_) {}
        }
      }
    } catch (_) {
      if (seq !== extPanelsSeq || gen !== extAuthGen) return;
      host.hidden = true;
    }
  }

  function wire() {
    if (!P()) return;
    $("#btnExtEvoRefresh")?.addEventListener("click", loadEvolution);
    $("#btnExtEvoAdd")?.addEventListener("click", addMilestone);
    $("#btnExtDevRefresh")?.addEventListener("click", loadDevices);
    $("#btnExtOpsRefresh")?.addEventListener("click", loadOps);
    $("#btnExtBackupNow")?.addEventListener("click", triggerServerBackup);
    $("#btnExtSqliteDownload")?.addEventListener("click", downloadSqliteSnapshot);
    $("#btnExtQqbotReload")?.addEventListener("click", reloadQqbot);
    $("#btnExtRevRefresh")?.addEventListener("click", loadPersonaRevisions);
    $("#btnExtConsoleClose")?.addEventListener("click", closeExtensionConsole);
    $("#btnExtConsoleNewTab")?.addEventListener("click", () => {
      if (!extConsoleUrl) return;
      if (window.pywebview?.api?.open_external_url) {
        window.pywebview.api.open_external_url(new URL(extConsoleUrl, window.location.origin).href);
      } else {
        window.open(extConsoleUrl, "_blank", "noopener,noreferrer");
      }
    });

    document.addEventListener("bh:authchanged", () => {
      // 使旧身份尚未返回的异步请求全部失效，并立刻清空敏感视图 DOM
      evoSeq++;
      devSeq++;
      opsSeq++;
      revSeq++;
      extAuthGen++;
      extPanelsSeq++;
      runExtCleanups();
      closeExtensionConsole();
      const host = $("#extPanelsHost");
      if (host) {
        host.innerHTML = "";
        host.hidden = true;
      }
      const devBox = $("#extDevBody");
      const revBox = $("#extRevBody");
      const evoBox = $("#extEvoBody");
      const opsBox = $("#extOpsBody");
      if (devBox) devBox.innerHTML = "<p class='hint'>身份已变更，正在重新读取…</p>";
      if (revBox) revBox.innerHTML = "<p class='hint'>身份已变更，正在重新读取…</p>";
      if (evoBox) evoBox.innerHTML = "<p class='hint'>身份已变更，正在重新读取…</p>";
      if (opsBox) opsBox.innerHTML = "<p class='hint'>身份已变更，正在重新读取…</p>";
      if (P().getCurrentTab() === "status") {
        loadExtensionPanels();
      }
    });

    document.addEventListener("bh:tabactivate", (ev) => {
      const key = ev?.detail?.key;
      if (key === "status") {
        loadEvolution();
        loadDevices();
        loadOps();
        loadExtensionPanels();
      } else if (key === "persona") {
        loadPersonaRevisions();
      }
    });

    // 首屏若是状态页，静默加载扩展卡片
    if (P().getCurrentTab() === "status") {
      loadEvolution();
      loadDevices();
      loadOps();
      loadExtensionPanels();
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", wire);
  } else {
    wire();
  }
})();
