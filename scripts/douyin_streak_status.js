// Read-only page function: no private message text, form values, or credentials.
// Pass to the browser's page evaluator; do not use badge color or count as a send gate.
export function readStreakStatus(expectedTitle) {
  const visible = element => {
    const rect = element.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0 && getComputedStyle(element).visibility === 'visible';
  };
  const show = selector => Array.from(document.querySelectorAll(selector)).filter(visible);
  if (location.origin !== 'https://www.douyin.com' || location.pathname !== '/chat') return 'unavailable';
  const loginFields = show('input').map(element => element.placeholder);
  const hasLoginForm = loginFields.some(label => /手机号|phone number/i.test(label)) &&
    loginFields.some(label => /验证码|verification code/i.test(label));
  const headers = show('.RightPanelHeadertitle');
  if (headers.length === 0) {
    const qrLabels = new Set(show('h1,h2,h3,[role="heading"],div,span,p')
      .filter(element => element.childElementCount === 0 &&
        !element.closest('[data-e2e="msg-item-content"], [data-e2e="conversation-item"]'))
      .map(element => element.textContent.trim().toLowerCase()));
    const hasQrLogin = (qrLabels.has('log in to douyin') && qrLabels.has('scan to log in')) ||
      (qrLabels.has('登录抖音') && qrLabels.has('扫码登录'));
    return hasLoginForm || hasQrLogin ? 'login_required' : 'unavailable';
  }
  if (hasLoginForm) return 'unavailable';
  if (headers.length !== 1) return 'unavailable';
  if (headers[0].textContent.trim() !== expectedTitle) return 'target_not_selected';
  const badges = show('.RightPanelHeadertitleContainer .commonStreakstreakContainer');
  return badges.length === 1 ? 'streak_status_unknown' : 'unavailable';
}
