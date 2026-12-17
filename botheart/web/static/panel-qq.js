/* QQ 管理模块（从 app.js 按职责拆出，通过 window.BHPanel 桥接基础工具） */
(() => {
  const BH = window.BHPanel;
  if (!BH) return;
  const { api, toast, reasonOf, readErrorHtml, uiPrompt, showLogin, readFailed, renderSegments, QQ_FACE_EMOJI } = BH;
  const $ = (sel) => document.querySelector(sel);

  let qqChats = [];
  let qqCurrent = null; // {type, id, name}
  let qqEarliestSeq = 0;
  let qqHistorySeq = 0;
  let qqChatListSeq = 0;
  let qqRequestListSeq = 0;
  const qqRequestWrites = new Map();
  let qqSending = false;
  let qqDraftVersion = 0;
  const qqTextDrafts = new Map();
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
  $("#btnQqAccountSave")?.addEventListener("click", () => saveQqAccount().catch((e) => toast(e.message, true)));

  /* ---- 好友 / 群申请 ---- */

  async function loadQqRequests() {
    const seq = ++qqRequestListSeq;
    const hint = $("#qqReqHint");
    const list = $("#qqReqList");
    if (!hint || !list) return;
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
    const pending = new Set(buttons);
    qqRequestWrites.set(req.flag, pending);
    for (const button of pending) button.disabled = true;
    let remark = "";
    let reason = "";
    try {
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
    if (!list) return;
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

  $("#qqChatFilter")?.addEventListener("input", renderQqChatList);

  async function selectQqChat(chat) {
    const prev = qqCurrent;
    const switching = !prev || prev.type !== chat.type || prev.id !== chat.id;
    const input = $("#qqChatText");
    if (switching && input) {
      if (prev) {
        const prevKey = `${prev.type}:${prev.id}`;
        if (input.value) qqTextDrafts.set(prevKey, input.value);
        else qqTextDrafts.delete(prevKey);
      }
      input.value = qqTextDrafts.get(`${chat.type}:${chat.id}`) || "";
    }
    qqCurrent = chat;
    if (switching) {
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

  $("#btnQqHistoryMore")?.addEventListener("click", () => loadQqHistory(true));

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

  function updateQqPendingHint() {
    const parts = [];
    if (qqPendingImages.length) parts.push(`待发图片 ${qqPendingImages.length} 张`);
    if (qqPendingFaces.length) parts.push("待发表情 " + qqPendingFaces.map((i) => QQ_FACE_EMOJI[i] || i).join(""));
    $("#qqPendingHint").textContent = parts.join("　");
  }

  $("#qqFaceSelect")?.addEventListener("change", (e) => {
    if (e.target.value) {
      qqPendingFaces.push(Number(e.target.value));
      e.target.value = "";
      updateQqPendingHint();
    }
  });

  $("#btnQqChatImage")?.addEventListener("click", () => $("#qqChatImage").click());

  $("#qqChatImage")?.addEventListener("change", (e) => {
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
    const targetKey = `${target.type}:${target.id}`;
    if (draftVer === qqDraftVersion) {
      if (input.value === draft) input.value = "";
      if (typeof qqTextDrafts !== "undefined") qqTextDrafts.delete(targetKey);
      qqPendingImages.splice(0, body.images.length);
      qqPendingFaces.splice(0, body.faces.length);
      updateQqPendingHint();
    } else if (typeof qqTextDrafts !== "undefined" && qqTextDrafts.get(targetKey) === draft) {
      qqTextDrafts.delete(targetKey);
    }
    if (qqCurrent === target) {
      await loadQqHistory(false);
    }
  }

  $("#btnQqChatSend")?.addEventListener("click", sendQqMessage);
  $("#qqChatText")?.addEventListener("keydown", (e) => {
    if (e.isComposing || e.keyCode === 229) return;
    if (e.key === "Enter") sendQqMessage();
  });

  $("#btnQqAdminRefresh")?.addEventListener("click", () => {
    loadQqAdmin().catch((e) => toast("刷新失败：" + e.message, true));
  });

  window.loadQqAdmin = loadQqAdmin;
  window.loadQqAccount = loadQqAccount;
})();
