"use strict";

const authoredPath = "/api/authored/plugins";
const authoredSettingsPath = "/api/authored/settings";
const authoredDetail = $("#authoredDetail");
const authoredStatus = $("#authoredStatus");
const authoredSettings = $("#authoredSettings");
const authoredSettingsStatus = $("#authoredSettingsStatus");
const authoredActions = {
  approve: "批准并启用", request_changes: "退修", reject: "驳回",
  archive: "仅留档", disable: "停用", rollback: "回滚",
  return: "退修", return_for_revision: "退修",
};
const authoredStates = {
  draft: "草稿", validating: "验证中", pending: "待审", approved: "已批准",
  rejected: "已驳回", revision_requested: "待退修", archived: "已留档",
  superseded: "已由新版替代", active: "已启用", disabled: "已停用", preparing: "正在准备发布",
};
const authoredCapabilities = {
  "input.csv": "读取本次请求由用户提供的 CSV",
  "reply.text": "向当前会话回复文本",
  "reply.csv": "向当前会话交付 CSV",
};
let authoredSelection = "";
let authoredRead = 0;
let authoredListRead = 0;
let authoredSaving = false;
let authoredSettingsSaving = false;
let authoredSettingsRead = 0;

function authoredText(value) {
  if (value == null || value === "") return "无";
  return typeof value === "string" ? value : JSON.stringify(value, null, 2);
}

function authoredPre(title, value, marker = "") {
  return `<h5>${title}</h5><pre ${marker}>${esc(authoredText(value))}</pre>`;
}

function authoredChannelId(channel) {
  return typeof channel === "string" ? channel : channel.id ?? channel.key;
}

function authoredChannelLabel(channels, id) {
  const channel = channels.find((item) => authoredChannelId(item) === id);
  if (!channel || typeof channel === "string") return id;
  return channel.label || (channel.key && channel.channel_id ? pluginChannelLabel(channel) : id);
}

function renderAuthoredSelection() {
  $("#authoredList").querySelectorAll("button[data-slug]").forEach((button) => {
    button.setAttribute("aria-pressed", String(button.dataset.slug === authoredSelection));
    button.disabled = authoredSaving;
  });
}

async function loadAuthoredList() {
  const read = ++authoredListRead;
  const list = $("#authoredList");
  const status = $("#authoredListStatus");
  status.textContent = "读取提案中…";
  try {
    const { items } = await api(authoredPath);
    if (read !== authoredListRead) return;
    list.innerHTML = items.map((item) => `<li class="plugin-item"><div class="plugin-info">
      <button class="btn" type="button" data-slug="${esc(item.slug)}">${esc(item.slug)}</button>
      <span>${esc(authoredStates[item.status] || item.status)}</span>
      <p>${esc(item.description)}</p></div></li>`).join("");
    status.textContent = items.length ? "" : "暂无自编插件提案。";
    renderAuthoredSelection();
  } catch (error) {
    if (read === authoredListRead) status.textContent = "读取提案失败：" + reasonOf(error);
  }
}

async function loadAuthoredDetail(slug, notice = "") {
  const read = ++authoredRead;
  authoredSelection = slug;
  renderAuthoredSelection();
  authoredDetail.replaceChildren();
  delete authoredDetail.dataset.slug;
  delete authoredDetail.dataset.revision;
  authoredStatus.textContent = notice || "读取版本详情中…";
  try {
    const detail = await api(authoredPath + "/" + encodeURIComponent(slug));
    if (read !== authoredRead) return;
    renderAuthoredDetail(detail);
    authoredStatus.textContent = notice;
  } catch (error) {
    if (read === authoredRead) authoredStatus.textContent = [notice, "读取版本详情失败：" + reasonOf(error)].filter(Boolean).join(" ");
  }
}

function authoredForm(action, target, channels, scope) {
  const hasScope = scope !== undefined;
  const requiredNote = ["request_changes", "reject"].includes(action);
  const title = authoredActions[action];
  const choices = (scope || []).map((id) => `<label><input name="channels" type="checkbox" value="${esc(id)}"> ${esc(authoredChannelLabel(channels, id))}</label>`).join("");
  return `<form class="authored-decision" data-action="${action}" data-digest="${esc(target.digest)}"
      data-verification-id="${esc(target.verification_id)}" ${hasScope ? "data-scoped" : ""}>
    <fieldset><legend>${title}${hasScope ? ` · ${esc(target.digest.slice(0, 12))}` : ""}</legend>
      ${hasScope ? `<div class="authored-choices" role="group" aria-label="目标会话">${choices || "暂无可选会话。"}</div>` : ""}
      <label>${requiredNote ? "说明（必填）" : "说明（可选）"}<textarea name="note" rows="2" maxlength="2000" ${requiredNote ? "required" : ""}></textarea></label>
      <button class="btn ${action === "approve" ? "btn-primary" : ""}" type="submit" ${hasScope && !choices ? "disabled" : ""}>${title}</button>
    </fieldset></form>`;
}

function renderAuthoredDetail(detail) {
  const { slug, revision, candidate } = detail;
  const channels = detail.channels || [];
  const eligible = channels.filter((channel) => !channel.denied && channel.allowed !== false).map(authoredChannelId);
  const deployments = detail.deployments || (detail.deployment ? [detail.deployment] : []);
  const verification = candidate?.verification;
  const decisions = detail.decisions || [];
  const actions = [];
  const reviewable = candidate?.digest && detail.status === "pending";
  if (reviewable) {
    if (candidate.approval_ready && candidate.verification_id != null) {
      actions.push(authoredForm("approve", candidate, channels, eligible));
    }
    actions.push(...["request_changes", "reject", "archive"].map((action) => authoredForm(action, candidate, channels)));
  }
  deployments.filter((deployment) => deployment.status === "active").forEach((deployment) =>
    actions.push(authoredForm("disable", deployment, channels, deployment.channels)));
  (detail.rollback_targets || []).forEach((target) => {
    const scope = target.channels.filter((id) => eligible.includes(id));
    if (scope.length) actions.push(authoredForm("rollback", target, channels, scope));
  });

  authoredDetail.innerHTML = `<article>
    <h4>${esc(slug)}</h4><p>${esc(detail.description || candidate?.manifest?.description)}</p>
    <p>审核状态：${esc(authoredStates[detail.status] || detail.status)} · 记录修订号 ${esc(revision)}</p>
    <p>候选摘要：<code>${esc(candidate?.digest || "无")}</code></p>
    <p>命令：${candidate?.manifest?.command ? `<code>/${esc(candidate.manifest.command)}</code>` : "无"}</p>
    <h5>申请的能力</h5>
    ${candidate?.manifest?.capabilities?.length ? `<ul>${candidate.manifest.capabilities.map((capability) =>
      `<li>${esc(authoredCapabilities[capability] || capability)}</li>`).join("")}</ul>` : "<p>暂无能力清单。</p>"}
    <h5>部署范围</h5>
    ${deployments.length ? `<ul>${deployments.map((deployment) => `<li><code>${esc(deployment.digest)}</code>
      ${esc(authoredStates[deployment.status] || deployment.status || "")} · ${esc(deployment.channels.map((id) => {
        const label = authoredChannelLabel(channels, id);
        return deployment.blocked_channels?.includes(id) ? `${label}（当前会话策略阻止运行）` : label;
      }).join("、"))}</li>`).join("")}</ul>` : "<p>当前没有生效版本。</p>"}
    ${deployments.length && !deployments.some((deployment) => deployment.status === "active") ? "<p>当前没有生效版本。</p>" : ""}
    <h5>独立验收</h5>
    <p>${verification ? `${verification.passed ? "通过" : "未通过"} · 记录 ${esc(verification.id)} · ${esc(authoredText(verification.environment))}` : "暂无验收记录。"}</p>
    <details><summary data-evidence>源码差异、依赖与验收样例</summary>
      <p>对比基线：<code>${esc(candidate?.diff_base_digest || "无")}</code></p>
      ${authoredPre("源码差异", candidate?.diff, "data-diff")}
      ${authoredPre("版本清单", candidate?.manifest)}
      ${authoredPre("能力变更", candidate?.capability_changes)}
      ${authoredPre("第三方依赖", candidate?.manifest?.dependencies)}
      ${authoredPre("未覆盖项", verification?.uncovered)}
      ${authoredPre("失败记录", verification?.failures)}
      ${(verification?.samples || []).map((sample) => `<section class="authored-sample">
        <h5>${esc(sample.name)}</h5>${authoredPre("输入", sample.input)}${authoredPre("实际输出", sample.output)}
        ${(sample.files || []).map((file) => `<button class="btn" type="button" data-download="${esc(file.name)}"
          data-url="${esc(file.url)}">下载 ${esc(file.name)}</button>`).join(" ")}
      </section>`).join("")}
    </details>
    ${(detail.versions || []).length ? `<details><summary>版本验收记录</summary><ul>
      ${detail.versions.map((version) => `<li><code>${esc(version.digest)}</code>
        · ${esc(authoredStates[version.status] || version.status)}
        · ${version.verification.passed ? "通过" : "未通过"}（记录 ${esc(version.verification.id)}）</li>`).join("")}
    </ul></details>` : ""}
    ${actions.length ? `<h5>主人决策</h5><div class="authored-actions">${actions.join("")}</div>` : ""}
    <details><summary>审核历史和用量</summary>
      ${decisions.length ? `<ul>${decisions.map((row) => `<li><strong>${esc(authoredActions[row.action] || row.action)}</strong>
        ${esc(typeof row.created_at === "number" ? fmtTime(row.created_at) : row.created_at)}
        <code>${esc(row.digest)}</code> ${esc((row.channels || []).map((id) => authoredChannelLabel(channels, id)).join("、"))}
        <p>${esc(row.note)}</p></li>`).join("")}</ul>` : "<p>暂无审核历史。</p>"}
      ${authoredPre("候选编写与验证用量", candidate?.usage)}
      ${authoredPre("插件用量", detail.usage)}
    </details>
  </article>`;
  authoredDetail.dataset.slug = slug;
  authoredDetail.dataset.revision = String(revision);
}

$("#authoredList").addEventListener("click", (event) => {
  const button = event.target.closest("button[data-slug]");
  if (button && !authoredSaving) loadAuthoredDetail(button.dataset.slug);
});

authoredDetail.addEventListener("submit", async (event) => {
  const form = event.target.closest("form[data-action]");
  if (!form) return;
  event.preventDefault();
  if (authoredSaving) return;
  const fields = new FormData(form);
  const channels = fields.getAll("channels");
  const note = fields.get("note").trim();
  if (form.hasAttribute("data-scoped") && !channels.length) {
    authoredStatus.textContent = "请至少选择一个目标会话。";
    return;
  }
  if (form.elements.note.required && !note) {
    authoredStatus.textContent = "请填写处理说明。";
    return;
  }
  const { action, digest, verificationId } = form.dataset;
  const { slug, revision } = authoredDetail.dataset;
  authoredSaving = true;
  authoredDetail.setAttribute("aria-busy", "true");
  renderAuthoredSelection();
  authoredDetail.querySelectorAll("fieldset").forEach((fieldset) => { fieldset.disabled = true; });
  authoredStatus.textContent = "正在提交决策…";
  try {
    const updated = await api(`${authoredPath}/${encodeURIComponent(slug)}/decisions`, {
      method: "POST",
      body: { action, digest, verification_id: verificationId ? Number(verificationId) : null,
        expected_revision: Number(revision), channels, note },
    });
    if (updated?.slug !== slug || !Number.isInteger(updated.revision) || updated.revision <= Number(revision)) {
      await loadAuthoredDetail(slug, "决策响应无法确认，请核对当前版本及审核历史。");
    } else {
      renderAuthoredDetail(updated);
      authoredStatus.textContent = authoredActions[action] + "决策已记录。";
    }
    await loadAuthoredList();
  } catch (error) {
    if (error.status === 409) {
      await Promise.all([loadAuthoredDetail(slug, "版本或部署范围已变化，请重新审阅后再提交。"), loadAuthoredList()]);
    } else {
      authoredStatus.textContent = "提交失败：" + reasonOf(error) + "。如连接中断，请刷新核对审核历史。";
    }
  } finally {
    authoredSaving = false;
    authoredDetail.removeAttribute("aria-busy");
    renderAuthoredSelection();
    authoredDetail.querySelectorAll("fieldset").forEach((fieldset) => { fieldset.disabled = false; });
  }
});

authoredDetail.addEventListener("click", async (event) => {
  const button = event.target.closest("button[data-download]");
  if (!button) return;
  button.disabled = true;
  try {
    const url = new URL(button.dataset.url, location.origin);
    if (url.origin !== location.origin || !url.pathname.startsWith(authoredPath + "/")) throw new Error("样例地址异常");
    const response = await fetch(url, { headers: { Authorization: "Bearer " + token }, redirect: "error" });
    if (response.status === 401) showLogin();
    if (!response.ok) throw new Error("HTTP " + response.status);
    const objectUrl = URL.createObjectURL(await response.blob());
    const link = document.createElement("a");
    link.href = objectUrl;
    link.download = button.dataset.download;
    link.click();
    setTimeout(() => URL.revokeObjectURL(objectUrl), 30_000);
  } catch (error) {
    toast("下载样例失败：" + reasonOf(error), true);
  } finally {
    button.disabled = false;
  }
});

function renderAuthoredSettings(settings) {
  for (const field of authoredSettings.querySelectorAll("input[name]")) {
    if (field.type === "checkbox") field.checked = settings[field.name];
    else field.value = settings[field.name];
  }
  authoredSettings.hidden = false;
}

async function loadAuthoredSettings() {
  if (authoredSettingsSaving) return;
  const read = ++authoredSettingsRead;
  authoredSettings.hidden = true;
  authoredSettingsStatus.textContent = "读取设置中…";
  try {
    const settings = await api(authoredSettingsPath);
    if (read !== authoredSettingsRead) return;
    renderAuthoredSettings(settings);
    authoredSettingsStatus.textContent = "";
  } catch (error) {
    if (read === authoredSettingsRead) authoredSettingsStatus.textContent = "读取设置失败：" + reasonOf(error);
  }
}

authoredSettings.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (authoredSettingsSaving) return;
  authoredSettingsSaving = true;
  ++authoredSettingsRead;
  const inputs = [...authoredSettings.querySelectorAll("input[name]")];
  const body = Object.fromEntries(inputs.map((field) => {
    if (field.type === "checkbox") return [field.name, field.checked];
    if (field.name === "max_cost_cny") return [field.name, field.value];
    return [field.name, field.valueAsNumber];
  }));
  const controls = [...inputs, authoredSettings.querySelector("button")];
  controls.forEach((control) => { control.disabled = true; });
  authoredSettingsStatus.textContent = "正在保存…";
  try {
    renderAuthoredSettings(await api(authoredSettingsPath, { method: "PUT", body }));
    authoredSettingsStatus.textContent = "设置已保存。";
  } catch (error) {
    authoredSettingsStatus.textContent = "保存失败：" + reasonOf(error);
  } finally {
    authoredSettingsSaving = false;
    controls.forEach((control) => { control.disabled = false; });
  }
});

async function loadAuthoredReview() {
  if (authoredSaving) return;
  await Promise.all([loadAuthoredList(), loadAuthoredSettings(),
    authoredSelection ? loadAuthoredDetail(authoredSelection) : null]);
}
