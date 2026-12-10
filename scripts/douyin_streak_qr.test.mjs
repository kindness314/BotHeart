import assert from 'node:assert/strict';
import { test } from 'node:test';
import { runInNewContext } from 'node:vm';
import { readStreakStatus } from './douyin_streak_status.js';

function probe(labels, chatVisible = false) {
  const element = text => typeof text === 'string'
    ? { textContent: text, childElementCount: 0, closest: () => null, getBoundingClientRect: () => ({width: 100, height: 20}) }
    : { ...element(text.label), childElementCount: text.wrapper ? 1 : 0, closest: () => text.message ? {} : null };
  return runInNewContext(`(${readStreakStatus})('pilot')`, {
    location: new URL('https://www.douyin.com/chat'),
    getComputedStyle: () => ({visibility: 'visible'}),
    document: { querySelectorAll(selector) {
      if (selector === '.RightPanelHeadertitle') return chatVisible ? [element('pilot')] : [];
      if (selector === 'h1,h2,h3,[role="heading"],div,span,p') return labels.map(element);
      return [];
    } },
  });
}

test('official QR login labels can indicate sign-out without SMS fields', () => {
  assert.equal(probe(['Log in to Douyin', 'Scan to Log In']), 'login_required');
});

test('isolated scan label or a simultaneous chat does not confirm sign-out', () => {
  assert.equal(probe(['Scan to Log In']), 'unavailable');
  assert.equal(probe(['Log in to Douyin', 'Scan to Log In'], true), 'unavailable');
});

test('message labels and aggregate wrapper text do not count as login controls', () => {
  assert.equal(probe(['Log in to Douyin', { label: 'Scan to Log In', message: true }]), 'unavailable');
  assert.equal(probe([{ label: 'Log in to Douyin', wrapper: true }, 'Scan to Log In']), 'unavailable');
});
