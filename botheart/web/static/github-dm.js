"use strict";

(() => {
  const root = "/api/github-dm";
  const panel = $("#githubDmPanel");
  const status = $("#githubDmStatus");
  const settings = $("#githubDmSettings");
  const grant = $("#githubDmGrant");
  const recipients = $("#githubDmRecipients");
  const errors = {
    authorization_expired: "授权已过期",
    rate_limited: "GitHub 请求受限",
    forbidden: "GitHub 权限或组织策略拒绝",
    provider_error: "GitHub 请求失败",
    unavailable: "GitHub 暂不可用",
    incomplete: "通知同步未完成",
    qq_unavailable: "QQ 投递不可用",
    credentials_error: "授权凭据不可用",
    delivery_unknown: "投递结果未知",
  };
  let snapshot;
  let busy = false;

  function render(data) {
    snapshot = data;
    settings.elements.enabled.checked = data.enabled;
    settings.elements.owner_only.checked = data.owner_only;
    settings.elements.poll_interval.value = data.poll_interval;
    settings.elements.delivery_limit.value = data.delivery_limit;
    settings.hidden = false;
    grant.hidden = data.owner_only;
    recipients.replaceChildren();
    for (const item of data.recipients) {
      const row = document.createElement("li");
      const details = [item.label, item.is_owner ? "主人" : item.eligible ? "已放行" : "未放行",
        item.bound ? "已绑定" : "未绑定", item.reminders ? "提醒开启" : "提醒关闭"];
      if (item.last_sync_at != null) details.push(`最近同步 ${fmtTime(item.last_sync_at)}`);
      if (item.last_error) details.push(`最近失败 ${Object.hasOwn(errors, item.last_error) ? errors[item.last_error] : "状态暂不可用"}`);
      row.textContent = details.join(" · ");
      if (item.eligible && !item.is_owner) {
        const button = document.createElement("button");
        button.className = "btn";
        button.type = "button";
        button.textContent = "撤销资格";
        button.dataset.githubDmRevoke = item.id;
        button.addEventListener("click", () => run(`/recipients/${encodeURIComponent(item.id)}`, {
          method: "DELETE", body: {expected_version: data.version},
        }, "已撤销资格"));
        row.append(" ", button);
      }
      recipients.append(row);
    }
  }

  function clearSnapshot() {
    snapshot = undefined;
    settings.hidden = true;
    grant.hidden = true;
    grant.reset();
    recipients.replaceChildren();
  }

  async function run(path, options, message) {
    if (busy) return;
    busy = true;
    panel.setAttribute("aria-busy", "true");
    panel.querySelectorAll("button").forEach((button) => { button.disabled = true; });
    status.textContent = "正在更新 GitHub 私聊状态…";
    try {
      render(await api(root + path, options));
      status.textContent = message;
      return true;
    } catch (error) {
      if (!options || error.status === 401 || error.status === 409 || error.status === 503) clearSnapshot();
      status.textContent = error.status === 409 ? "配置已变更，请刷新后重试" : error.message;
      return false;
    } finally {
      busy = false;
      panel.removeAttribute("aria-busy");
      panel.querySelectorAll("button").forEach((button) => { button.disabled = false; });
    }
  }

  $("#githubDmRefresh").addEventListener("click", () => run("", undefined, "已刷新 GitHub 私聊状态"));
  settings.addEventListener("submit", (event) => {
    event.preventDefault();
    if (!snapshot) return;
    run("/settings", {method: "PATCH", body: {
      expected_version: snapshot.version,
      enabled: settings.elements.enabled.checked,
      owner_only: settings.elements.owner_only.checked,
      poll_interval: settings.elements.poll_interval.valueAsNumber,
      delivery_limit: settings.elements.delivery_limit.valueAsNumber,
    }}, "已保存 GitHub 私聊设置");
  });
  grant.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!snapshot) return;
    const saved = await run("/recipients", {method: "POST", body: {
      expected_version: snapshot.version, openid: grant.elements.openid.value.trim(),
    }}, "已放行用户");
    if (saved) grant.reset();
  });
})();
