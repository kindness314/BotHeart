/**
 * Web 声明式扩展卡片通用渲染器（与 Android Companion v0.4.62 共享同一份语义契约）。
 *
 * 严格约束：
 * - 100% 纯 DOM API（createElement / textContent），零 innerHTML 拼接；
 * - 自动携带 expected_revision（409 版本冲突时友好提示并立刻重读最新状态）；
 * - 任何只注册了后端 CompanionCardSpec 的新扩展，在 Web 功能中心零前端代码即可直接渲染。
 */

function toneBorder(tone) {
  if (tone === "ok" || tone === "good" || tone === "success") return "var(--ok, #2e9e6f)";
  if (tone === "warn" || tone === "warning") return "var(--warn, #e0a800)";
  if (tone === "danger" || tone === "error") return "var(--err, #d9534f)";
  return "var(--line)";
}

/**
 * 挂载并托管单个声明式扩展卡片。
 * @param {object} opts
 * @param {HTMLElement} opts.container
 * @param {string} opts.extId
 * @param {string} opts.title
 * @param {string} opts.subtitle
 * @param {object} opts.panel - window.BHPanel 桥接对象
 */
export function mountDeclarativeCard({ container, extId, title, subtitle, panel }) {
  let disposed = false;
  let inFlight = false;
  let acting = false;
  let currentRevision = null;

  container.textContent = "";
  const wrap = document.createElement("div");
  wrap.className = "card rv seen";
  wrap.dataset.extDeclarativeId = extId;

  const head = document.createElement("div");
  head.className = "row";
  head.style.cssText = "justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;";

  const titleWrap = document.createElement("div");
  const h3 = document.createElement("h3");
  h3.style.margin = "0";
  h3.textContent = title || extId;
  titleWrap.appendChild(h3);
  if (subtitle) {
    const sub = document.createElement("p");
    sub.className = "hint";
    sub.style.margin = "2px 0 0";
    sub.textContent = subtitle;
    titleWrap.appendChild(sub);
  }

  const headRight = document.createElement("div");
  headRight.className = "row";
  headRight.style.gap = "8px";

  const revBadge = document.createElement("span");
  revBadge.className = "badge";
  revBadge.textContent = "声明式";

  const btnRefresh = document.createElement("button");
  btnRefresh.type = "button";
  btnRefresh.className = "btn btn-sm";
  btnRefresh.textContent = "刷新";
  btnRefresh.addEventListener("click", () => refresh(false));

  headRight.appendChild(revBadge);
  headRight.appendChild(btnRefresh);
  head.appendChild(titleWrap);
  head.appendChild(headRight);
  wrap.appendChild(head);

  const body = document.createElement("div");
  body.style.cssText = "margin-top:10px;display:grid;gap:10px;";
  body.textContent = "正在读取扩展状态…";
  wrap.appendChild(body);
  container.appendChild(wrap);

  async function runAction(actionId, payload, confirmSpec) {
    if (acting || disposed) return;
    if (confirmSpec && confirmSpec.message) {
      const ok = await panel.uiConfirm(String(confirmSpec.message), {
        title: String(confirmSpec.title || "确认操作"),
        okText: String(confirmSpec.ok_label || "确认"),
      });
      if (!ok || disposed) return;
    }
    acting = true;
    btnRefresh.disabled = true;
    try {
      const reqBody = Object.assign({}, payload || {});
      if (typeof currentRevision === "number") {
        reqBody.expected_revision = currentRevision;
      }
      const res = await panel.api(
        "/api/extensions/" + encodeURIComponent(extId) + "/actions/" + encodeURIComponent(actionId),
        { method: "POST", body: reqBody }
      );
      if (disposed) return;
      if (typeof res?.revision === "number") currentRevision = res.revision;
      panel.toast(res?.message || (res?.ok === false ? "操作未完成" : "操作已执行"), res?.ok === false);
      await refresh(false);
    } catch (e) {
      if (disposed) return;
      if (e?.status === 409) {
        panel.toast("其他终端刚刚更新了状态（409 版本冲突），已自动刷新，请核对后再试", true);
        await refresh(false);
      } else {
        panel.toast("执行失败：" + panel.reasonOf(e), true);
      }
    } finally {
      acting = false;
      btnRefresh.disabled = false;
    }
  }

  function renderCard(data) {
    body.textContent = "";
    const meta = data?._meta;
    if (meta && typeof meta.revision === "number") {
      currentRevision = meta.revision;
      revBadge.textContent = "v" + String(meta.revision);
    }

    if (data?.error && !data?.reachable) {
      const p = document.createElement("p");
      p.className = "hint";
      p.textContent = "当前不可达：" + String(data.error);
      body.appendChild(p);
    }

    // Banner
    if (data?.banner && Array.isArray(data.banner.lines) && data.banner.lines.length) {
      const ban = document.createElement("div");
      ban.style.cssText =
        "padding:8px 10px;border-radius:8px;border:1px solid " +
        toneBorder(data.banner.tone) +
        ";background:var(--surface-2,rgba(255,255,255,0.03));display:grid;gap:2px;";
      for (const ln of data.banner.lines) {
        const p = document.createElement("div");
        p.style.fontSize = "13px";
        p.textContent = String(ln);
        ban.appendChild(p);
      }
      body.appendChild(ban);
    }

    // Summary lines
    if (Array.isArray(data?.summary_lines) && data.summary_lines.length) {
      const sumBox = document.createElement("div");
      sumBox.style.cssText = "display:grid;gap:4px;";
      for (const ln of data.summary_lines) {
        const p = document.createElement("p");
        p.className = "hint";
        p.style.margin = "0";
        p.textContent = String(ln);
        sumBox.appendChild(p);
      }
      body.appendChild(sumBox);
    }

    // KPI metrics
    if (Array.isArray(data?.metrics) && data.metrics.length) {
      const grid = document.createElement("div");
      grid.style.cssText = "display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:8px;";
      for (const m of data.metrics) {
        if (!m || !m.label) continue;
        const tile = document.createElement("div");
        tile.style.cssText =
          "padding:10px 12px;border-radius:10px;border:1px solid " +
          toneBorder(m.tone) +
          ";background:var(--surface-2,rgba(255,255,255,0.03));display:flex;flex-direction:column;gap:4px;";
        const vEl = document.createElement("div");
        vEl.style.cssText = "font-size:18px;font-weight:700;font-variant-numeric:tabular-nums;";
        vEl.textContent = String(m.value ?? "—");
        const lEl = document.createElement("div");
        lEl.className = "hint";
        lEl.style.cssText = "font-size:12px;margin:0;";
        lEl.textContent = String(m.label);
        tile.appendChild(vEl);
        tile.appendChild(lEl);
        grid.appendChild(tile);
      }
      body.appendChild(grid);
    }

    // Chip groups
    if (Array.isArray(data?.chip_groups) && data.chip_groups.length) {
      for (const grp of data.chip_groups) {
        if (!grp || !Array.isArray(grp.items) || !grp.items.length) continue;
        const sec = document.createElement("div");
        sec.style.cssText = "display:grid;gap:6px;";
        if (grp.title) {
          const lbl = document.createElement("span");
          lbl.className = "hint";
          lbl.style.fontSize = "12px";
          lbl.textContent = String(grp.title);
          sec.appendChild(lbl);
        }
        const row = document.createElement("div");
        row.style.cssText = "display:flex;flex-wrap:wrap;gap:6px;";
        for (const it of grp.items) {
          if (!it) continue;
          const b = document.createElement("button");
          b.type = "button";
          const isSel = String(it.value ?? "") === String(grp.selected ?? "");
          b.className = "btn btn-sm" + (isSel ? " btn-primary" : "");
          b.textContent = String(it.label || it.value || "");
          b.disabled = grp.enabled === false || acting;
          b.addEventListener("click", () => {
            const p = {};
            if (grp.param_key) p[grp.param_key] = it.value;
            runAction(String(grp.action || ""), p, null);
          });
          row.appendChild(b);
        }
        sec.appendChild(row);
        body.appendChild(sec);
      }
    }

    // Structured rows
    if (Array.isArray(data?.rows) && data.rows.length) {
      const listSec = document.createElement("div");
      listSec.style.cssText = "display:grid;gap:6px;";
      if (data.rows_title) {
        const hdr = document.createElement("strong");
        hdr.style.fontSize = "13px";
        hdr.textContent = String(data.rows_title);
        listSec.appendChild(hdr);
      }
      for (const r of data.rows) {
        if (!r || !r.title) continue;
        const item = document.createElement("div");
        item.style.cssText =
          "display:flex;justify-content:space-between;align-items:center;gap:8px;padding:6px 10px;" +
          "border-radius:8px;border:1px solid " +
          toneBorder(r.tone) +
          ";font-size:13px;";
        const left = document.createElement("strong");
        left.textContent = String(r.title);
        const mid = document.createElement("span");
        mid.className = "hint";
        mid.style.flex = "1";
        mid.textContent = String(r.detail || "");
        item.appendChild(left);
        item.appendChild(mid);
        if (r.badge) {
          const bd = document.createElement("span");
          bd.className = "badge";
          bd.textContent = String(r.badge);
          item.appendChild(bd);
        }
        listSec.appendChild(item);
      }
      body.appendChild(listSec);
    }

    // Action rows
    if (Array.isArray(data?.action_rows) && data.action_rows.length) {
      const actSec = document.createElement("div");
      actSec.style.cssText = "display:grid;gap:8px;padding-top:6px;border-top:1px solid var(--line);";
      for (const aRow of data.action_rows) {
        if (!Array.isArray(aRow) || !aRow.length) continue;
        const line = document.createElement("div");
        line.className = "row";
        line.style.cssText = "gap:8px;flex-wrap:wrap;";
        for (const a of aRow) {
          if (!a || !a.id) continue;
          const b = document.createElement("button");
          b.type = "button";
          b.className = "btn btn-sm" + (a.style === "primary" ? " btn-primary" : "");
          b.textContent = String(a.label || a.id);
          b.disabled = a.enabled === false || acting;
          b.addEventListener("click", () => runAction(String(a.id), a.payload || {}, a.confirm || null));
          line.appendChild(b);
        }
        actSec.appendChild(line);
      }
      body.appendChild(actSec);
    }
  }

  async function refresh(silent) {
    if (disposed || inFlight) return;
    inFlight = true;
    if (!silent && !body.dataset.loaded) body.textContent = "正在读取扩展状态…";
    try {
      const data = await panel.api("/api/extensions/" + encodeURIComponent(extId) + "/card");
      if (disposed) return;
      body.dataset.loaded = "1";
      renderCard(data);
    } catch (e) {
      if (disposed || silent) return;
      body.textContent = "读取扩展卡片失败：" + panel.reasonOf(e);
    } finally {
      inFlight = false;
    }
  }

  refresh(false);

  return {
    refresh: () => refresh(true),
    dispose() {
      disposed = true;
    },
  };
}
