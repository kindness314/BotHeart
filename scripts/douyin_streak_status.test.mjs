import assert from 'node:assert/strict';
import { test } from 'node:test';
import { runInNewContext } from 'node:vm';
import { readStreakStatus } from './douyin_streak_status.js';

const target = '示例好友';
const header = '.RightPanelHeadertitle';
const badge = '.RightPanelHeadertitleContainer .commonStreakstreakContainer';
function element(textContent = '', { placeholder = '', hidden = false } = {}) {
  return { textContent, placeholder, getBoundingClientRect: () => ({ width: hidden ? 0 : 30, height: 20 }) };
}
function probe(selectors, url = 'https://www.douyin.com/chat?isPopup=1') {
  return runInNewContext(`(${readStreakStatus})(target)`, {
    target, location: new URL(url), getComputedStyle: () => ({ visibility: 'visible' }),
    document: { querySelectorAll: selector => selectors[selector] ?? [] },
  });
}

test('a numeric streak badge does not establish whether renewal is due', () => {
  assert.equal(probe({ [header]: [element(target)], [badge]: [element('414')] }), 'streak_status_unknown');
});

test('another chat never counts as the pilot target', () => {
  assert.equal(probe({ [header]: [element('另一条会话')], [badge]: [element('414')] }), 'target_not_selected');
});

test('an ambiguous chat header is not accepted', () => {
  assert.equal(probe({ [header]: [element(target), element(target)], [badge]: [element('414')] }), 'unavailable');
});

test('a login prompt and stale chat header are contradictory, not ready', () => {
  const fields = [element('', { placeholder: '请输入手机号' }), element('', { placeholder: '请输入验证码' })];
  assert.equal(probe({ input: fields }), 'login_required');
  assert.equal(probe({ input: fields, [header]: [element(target)], [badge]: [element('414')] }), 'unavailable');
});

test('hidden login fields do not make a visible chat look signed out', () => {
  const fields = [element('', { placeholder: '手机号', hidden: true }), element('', { placeholder: '验证码', hidden: true })];
  assert.equal(probe({ input: fields, [header]: [element(target)], [badge]: [element('414')] }), 'streak_status_unknown');
});

test('a network error or alternate origin does not become a login notification', () => {
  assert.equal(probe({}), 'unavailable');
  assert.equal(probe({ [header]: [element(target)], [badge]: [element('414')] }, 'https://example.com/chat'), 'unavailable');
});
