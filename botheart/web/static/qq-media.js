"use strict";

(() => {
  const root = "/api/qq-media";
  const status = $("#qqMediaStatus");
  const scopeForm = $("#qqMediaScope");
  const policyForm = $("#qqMediaPolicy");
  const voiceForm = $("#qqMediaVoice");
  let policy;
  let busy = false;
  const urls = new Map();

  function clearMedia(element) {
    const url = urls.get(element);
    if (url) URL.revokeObjectURL(url);
    urls.delete(element);
    element.removeAttribute("src");
    if (element instanceof HTMLMediaElement) element.load();
    element.hidden = true;
  }

  function showMedia(element, blob) {
    clearMedia(element);
    const url = URL.createObjectURL(blob);
    urls.set(element, url);
    element.src = url;
    element.hidden = false;
  }

  const stageNames = {
    image_upload: "图片上传", image_send: "图片发送", voice_synthesis: "语音合成",
    voice_transcode: "语音转码", voice_upload: "语音上传", voice_send: "语音发送",
  };
  const outcomeNames = {reserved: "已预留", success: "成功", failed: "失败", unknown: "结果未知"};
  const actionNames = {
    policy_update: "会话权限更新", collection_auto: "自主收藏", collection_explicit: "明确收藏",
    collection_quota: "收藏额度不足", image_update: "素材更新", image_delete: "素材删除",
    share_grant: "授权共享", share_revoke: "撤销共享",
  };

  const usageMetrics = {
    characters: "字符", duration_seconds: "秒", silk_size: "SILK 字节", elapsed_ms: "毫秒（处理耗时）",
  };

  function recordRows(items, describe) {
    if (!items.length) return '<p class="hint">暂无记录</p>';
    return `<ul>${items.map((item) => `<li>${esc([fmtTime(item.created_at), item.scope, ...describe(item)]
      .filter(Boolean).join(" · "))}</li>`).join("")}</ul>`;
  }

  function renderImage(item) {
    const id = esc(item.id);
    const shares = (item.shared_targets || []).map((scope) => `
      <li>${esc(scope)} <button class="btn" type="button" data-revoke="${esc(scope)}">撤权</button></li>`).join("");
    return `<details data-media-image="${id}" data-version="${item.version}" data-enabled="${item.enabled}">
      <summary>${esc(item.title || item.id)} · ${esc(item.scope)} · ${item.enabled ? "启用" : "禁用"}</summary>
      <p>画面描述 ${esc(item.description || "未记录")}</p>
      <p>收藏方式 ${item.collection_mode === "auto" ? "自主收藏" : item.collection_mode === "explicit" ? "明确收藏" : "未记录"}</p>
      <p>收藏原因 ${esc(item.collection_reason || "未记录")}</p>
      <p>${esc(item.mime)} · ${esc(item.size)} 字节 · 版本 ${item.version}</p>
      <p>摘要 ${esc(item.digest)} · 收藏 ${esc(fmtTime(item.created_at))} · 最近使用 ${esc(fmtTime(item.last_used_at))}</p>
      <button class="btn" type="button" data-preview>预览图片</button>
      <img hidden alt="收藏素材预览">
      <form data-tags><label>标签（用逗号分隔） <input name="tags" value="${esc(item.tags.join(", "))}"></label>
        <button class="btn" type="submit">保存标签</button></form>
      <form data-share><label>共享目标会话 <input name="target" list="qqMediaScopes" required></label>
        <button class="btn" type="submit">授权共享</button></form>
      ${shares ? `<ul aria-label="授权会话">${shares}</ul>` : '<p class="hint">当前仅来源会话可使用</p>'}
      <button class="btn" type="button" data-toggle>${item.enabled ? "禁用素材" : "启用素材"}</button>
      <button class="btn" type="button" data-delete>删除素材</button>
    </details>`;
  }

  async function refresh() {
    const data = await request(root);
    const images = $("#qqMediaImages");
    const open = new Set([...images.querySelectorAll("details[open]")].map((row) => row.dataset.mediaImage));
    images.querySelectorAll("img").forEach(clearMedia);
    images.innerHTML = data.images.map(renderImage).join("") || '<p class="hint">暂无收藏素材</p>';
    images.querySelectorAll("details").forEach((row) => { row.open = open.has(row.dataset.mediaImage); });
    const scopes = new Set([...data.policies, ...data.images].map((row) => row.scope));
    $("#qqMediaScopes").innerHTML = [...scopes].map((scope) => `<option value="${esc(scope)}"></option>`).join("");
    $("#qqMediaUsage").innerHTML = recordRows(data.usage, (item) => [
      stageNames[item.stage] || item.stage, outcomeNames[item.outcome] || item.outcome,
      item.reason, item.receipt && `回执 ${item.receipt}`,
      ...Object.entries(usageMetrics).flatMap(([name, unit]) =>
        Number.isFinite(item.metrics?.[name]) ? [`${item.metrics[name]} ${unit}`] : []),
    ]);
    $("#qqMediaAudit").innerHTML = recordRows(data.audit, (item) => [
      actionNames[item.action] || item.action, item.image_id, item.target_scope,
    ]);
  }

  function policyPath(scope) {
    return `${root}/policy?${new URLSearchParams({ scope })}`;
  }

  function renderPolicy(value) {
    clearMedia(voiceForm.querySelector("audio"));
    policy = value;
    const select = policyForm.elements.voice_name;
    select.replaceChildren(...value.voices.map(({name, label}) => new Option(label, name)));
    if (!value.voices.some(({name}) => name === value.voice_name)) {
      const unavailable = new Option(`已保存音色（当前不可用） · ${value.voice_name}`, value.voice_name);
      unavailable.disabled = true;
      select.add(unavailable);
    }
    for (const input of policyForm.querySelectorAll("input, select")) {
      if (input.type === "checkbox") input.checked = value[input.name];
      else input.value = value[input.name];
    }
    policyForm.hidden = voiceForm.hidden = false;
  }

  function clearPrivate() {
    [...urls.keys()].forEach(clearMedia);
    for (const selector of ["#qqMediaImages", "#qqMediaUsage", "#qqMediaAudit", "#qqMediaScopes"]) {
      $(selector).replaceChildren();
    }
    policy = undefined;
    policyForm.hidden = voiceForm.hidden = true;
    scopeForm.reset();
    policyForm.reset();
    voiceForm.reset();
    status.textContent = "";
  }

  async function request(...args) {
    const credential = token;
    const result = await api(...args);
    if (credential !== token) throw new DOMException("登录令牌已更改", "AbortError");
    return result;
  }

  async function run(action, success) {
    if (busy) return;
    busy = true;
    status.textContent = "正在处理…";
    try {
      await action();
      status.textContent = success;
    } catch (error) {
      if (error.name === "AbortError") return;
      if (error.unauthorized) clearPrivate();
      status.textContent = error.status === 409 ? "记录已被其他操作更新。请刷新后重试。" : `操作失败：${error.message}`;
    } finally {
      busy = false;
    }
  }

  function mutate(row, suffix, method, fields, success) {
    const body = { expected_version: Number(row.dataset.version), ...fields };
    const path = `${root}/images/${encodeURIComponent(row.dataset.mediaImage)}${suffix}`;
    return run(async () => {
      await request(path, { method, body });
      await refresh();
    }, success);
  }

  $("#qqMediaRefresh").addEventListener("click", () => run(async () => {
    await refresh();
    if (policy && scopeForm.elements.scope.value.trim() === policy.scope) {
      renderPolicy(await request(policyPath(policy.scope)));
    }
  }, "已刷新媒体记录"));

  const images = $("#qqMediaImages");
  images.addEventListener("submit", (event) => {
    event.preventDefault();
    const form = event.target;
    const row = form.closest("[data-media-image]");
    if (form.hasAttribute("data-tags")) {
      const tags = form.elements.tags.value.split(/[,，]/).map((tag) => tag.trim()).filter(Boolean);
      mutate(row, "", "PATCH", { tags }, "标签已保存");
    } else {
      mutate(row, "/share", "PUT", { target_scope: form.elements.target.value.trim(), enabled: true }, "已授权共享");
    }
  });

  images.addEventListener("click", (event) => {
    const button = event.target.closest("button");
    if (!button) return;
    const row = button.closest("[data-media-image]");
    if (button.hasAttribute("data-preview")) {
      const path = `${root}/images/${encodeURIComponent(row.dataset.mediaImage)}/preview`;
      run(async () => showMedia(row.querySelector("img"), await request(path, {}, { binary: true })), "预览已载入");
    } else if (button.dataset.revoke) {
      mutate(row, "/share", "PUT", { target_scope: button.dataset.revoke, enabled: false }, "已撤销共享");
    } else if (button.hasAttribute("data-toggle")) {
      const enabled = row.dataset.enabled !== "true";
      mutate(row, "", "PATCH", { enabled }, enabled ? "素材已启用" : "素材已禁用");
    } else if (button.hasAttribute("data-delete") && window.confirm("确认删除这张素材？其所有共享权限也将移除。")) {
      mutate(row, "", "DELETE", {}, "素材已删除");
    }
  });

  scopeForm.addEventListener("input", () => {
    policyForm.hidden = voiceForm.hidden = true;
    clearMedia(voiceForm.querySelector("audio"));
  });
  scopeForm.addEventListener("submit", (event) => {
    event.preventDefault();
    const scope = scopeForm.elements.scope.value.trim();
    run(async () => {
      const value = await request(policyPath(scope));
      if (scopeForm.elements.scope.value.trim() === scope) renderPolicy(value);
    }, `已读取 ${scope} 的会话权限`);
  });

  policyForm.addEventListener("submit", (event) => {
    event.preventDefault();
    const { scope, version } = policy;
    const body = { expected_version: version };
    for (const input of policyForm.querySelectorAll("input, select")) {
      if (input.name === "voice_name" && input.value === policy.voice_name) continue;
      body[input.name] = input.type === "checkbox" ? input.checked :
        input.type === "number" ? input.valueAsNumber : input.value.trim();
    }
    run(async () => {
      const value = await request(policyPath(scope), { method: "PATCH", body });
      if (scopeForm.elements.scope.value.trim() === scope) renderPolicy(value);
      await refresh();
    }, "会话权限已保存");
  });

  voiceForm.addEventListener("submit", (event) => {
    event.preventDefault();
    const audio = voiceForm.querySelector("audio");
    const scope = policy.scope;
    const body = { scope, text: voiceForm.elements.text.value };
    run(async () => {
      clearMedia(audio);
      const blob = await request(`${root}/voice/preview`, { method: "POST", body }, { binary: true });
      if (scopeForm.elements.scope.value.trim() === scope) showMedia(audio, blob);
    }, "语音试听已合成");
  });

  window.addEventListener("pagehide", () => [...urls.keys()].forEach(clearMedia));
  $("#btnLoginOk").addEventListener("click", clearPrivate);
})();
