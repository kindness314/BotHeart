/**
 * BotHeart 前端公共 UI 原语模块（ES Module，C3 拆分第一步）。
 *
 * 包含：无障碍模态层栈、确认/输入弹窗、Toast 提示、HTML 转义、时间格式化与统一错误文案原语。
 */

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

const modalLayers = [];
const modalBackground = () => $$("header.topbar, .news, #guardrailBanner, #syncConflictBanner, #viewport, .pager");

export function hasOpenModal() {
  return modalLayers.length > 0;
}

export function getTopModal() {
  return modalLayers.at(-1)?.modal || null;
}

export function openModalLayer(modal, focus) {
  if (!modal || !modal.classList.contains("hidden")) return;
  const background = modalLayers.length ? [modalLayers.at(-1).modal] : modalBackground();
  modalLayers.push({ modal, previous: document.activeElement, background });
  for (const el of background) el.inert = true;
  modal.classList.remove("hidden");
  focus?.focus({ preventScroll: true });
}

export function closeModalLayer(modal) {
  if (modalLayers.at(-1)?.modal !== modal) return;
  const { previous, background } = modalLayers.pop();
  modal.classList.add("hidden");
  for (const el of background) el.inert = false;
  if (previous?.isConnected) previous.focus({ preventScroll: true });
}

let dialogResolver = null;

export function openDialog({
  title = "请确认",
  message = "",
  okText = "确认",
  cancelText = "取消",
  promptMode = false,
  defaultValue = "",
  placeholder = "",
} = {}) {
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
        e.stopPropagation();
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

export function uiConfirm(message, opts = {}) {
  return openDialog(Object.assign({ title: "请确认", message, promptMode: false }, opts));
}

export function uiPrompt(message, opts = {}) {
  return openDialog(Object.assign({ title: "请输入", message, promptMode: true }, opts));
}

export function toast(msg, isError = false) {
  const el = $("#toast");
  if (!el) return;
  el.textContent = msg;
  const announcement = $(isError ? "#toastAlert" : "#toastStatus");
  const other = $(isError ? "#toastStatus" : "#toastAlert");
  if (other) other.textContent = "";
  if (announcement) announcement.replaceChildren(document.createTextNode(msg));
  el.classList.toggle("error", Boolean(isError));
  el.classList.remove("hidden");
  clearTimeout(toast._timer);
  toast._timer = setTimeout(() => el.classList.add("hidden"), 2600);
}

export function fmtTime(ts) {
  if (!ts) return "-";
  return new Date(ts * 1000).toLocaleString("zh-CN", { hour12: false });
}

export function esc(s) {
  return String(s == null ? "" : s)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

export function reasonOf(e) {
  const raw = String((e && e.message) || "").trim();
  if (!raw) return "未知原因";
  if (/failed to fetch|networkerror|load failed|network request failed/i.test(raw)) return "网络不可用";
  return raw;
}

export function readFailed(reason) {
  return "读取失败：" + reason + "。可稍后重试。";
}

export function readErrorHtml(reason) {
  return "<p class='empty-state error-state' role='status'>" + esc(readFailed(reason)) + "</p>";
}

window.BHCoreUI = Object.freeze({
  hasOpenModal,
  getTopModal,
  openModalLayer,
  closeModalLayer,
  openDialog,
  uiConfirm,
  uiPrompt,
  toast,
  fmtTime,
  esc,
  reasonOf,
  readFailed,
  readErrorHtml,
});
