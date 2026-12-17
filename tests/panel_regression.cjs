const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { test } = require('node:test');
const vm = require('node:vm');

const source = readFileSync('botheart/web/static/app.js', 'utf8');
const qqSource = readFileSync('botheart/web/static/panel-qq.js', 'utf8');
const coreApiSource = readFileSync('botheart/web/static/core/api.js', 'utf8');
const coreUiSource = readFileSync('botheart/web/static/core/ui.js', 'utf8');
const allSources = [source, qqSource, coreApiSource, coreUiSource];

function panelFunction(name) {
  for (const src of allSources) {
    const match = src.match(new RegExp(`^([ ]*)(?:export )?(?:async )?function ${name}\\(`, 'm'));
    if (match) {
      const indent = match[1];
      const start = match.index;
      const end = src.indexOf(`\n${indent}}`, start);
      assert.ok(end >= 0, `${name} end`);
      return src.slice(start, end + indent.length + 2).replace(/^([ ]*)export /, '$1');
    }
  }
  assert.fail(name);
}

function panelListener(id, type) {
  for (const src of allSources) {
    const match = src.match(new RegExp(`^([ ]*)\\$\\("#${id}"\\)\\??\\.addEventListener\\("${type}",`, 'm'));
    if (match) {
      const indent = match[1];
      const start = match.index;
      const end = src.indexOf(`\n${indent}});`, start);
      assert.ok(end >= 0, `${id} end`);
      return src.slice(start, end + indent.length + 4);
    }
  }
  assert.fail(id);
}

test('loading the persona restores saved examples for editing', async () => {
  const examples = [{user: '你叫什么？', bot: '我叫心。'}];
  let rendered;
  const context = vm.createContext({
    api: async () => ({dialogue_examples: examples}), setVal() {},
    renderExamples() { rendered = context.personaExamples; },
    renderPersonaLayers() {}, loadGrowth() {}, personaExamples: [],
  });
  await vm.runInContext(`${panelFunction('loadPersona')}\nloadPersona();`, context);
  assert.equal(JSON.stringify(rendered), JSON.stringify(examples));
});

test('cancelling either optional QQ request note leaves the request untouched', async () => {
  const sent = [];
  const notices = [];
  const buttons = [{ disabled: false }, { disabled: false }];
  const context = vm.createContext({
    buttons, qqRequestWrites: new Map(), prompt: () => null, uiPrompt: async () => null,
    api: async (...request) => sent.push(request), toast: (...args) => notices.push(args),
  });
  await vm.runInContext(`${panelFunction('handleQqRequest')}
    Promise.all([
      handleQqRequest({kind:'friend', flag:'1'}, true, buttons),
      handleQqRequest({kind:'group', flag:'2'}, false, buttons),
    ]);`, context);
  assert.deepEqual(sent, []);
  assert.deepEqual(notices, []);
  assert.ok(buttons.every(button => !button.disabled));
});

test('a QQ request row locks both decisions through a list refresh and unlocks on failure', async () => {
  const request = { kind: 'friend', flag: '11', user_id: '22', handled: false };
  const buttons = [];
  const calls = [];
  const notices = [];
  let fail;
  const pending = new Promise((resolve, reject) => { fail = reject; });
  const context = vm.createContext({
    request, qqRequestWrites: new Map(), $: () => ({ appendChild() {} }),
    document: { createElement(tag) {
      const node = { disabled: false, appendChild() {} };
      if (tag === 'button') buttons.push(node);
      return node;
    } },
    prompt: () => '', uiPrompt: async () => '', api: (path, options) => { calls.push({ path, options }); return pending; },
    toast: (message) => notices.push(message),
  });
  vm.runInContext(`${panelFunction('renderQqRequest')}
    ${panelFunction('handleQqRequest')}
    renderQqRequest(request);`, context);
  const approval = buttons[0].onclick();
  assert.ok(buttons.every(button => button.disabled));
  vm.runInContext('renderQqRequest({...request});', context);
  assert.ok(buttons.slice(2).every(button => button.disabled));
  await buttons[3].onclick();
  assert.equal(calls.length, 1);
  assert.equal(calls[0].path, '/api/qq/requests/handle');
  assert.equal(JSON.stringify(calls[0].options),
    '{"method":"POST","body":{"kind":"friend","flag":"11","sub_type":"","approve":true,"remark":"","reason":""}}');
  fail(new Error('fixture failure'));
  await approval;
  assert.ok(buttons.slice(2).every(button => !button.disabled));
  assert.match(notices.at(-1), /fixture failure/);
});

function qqSender(api) {
  const button = { disabled: false };
  const input = { value: '你好' };
  const notices = [];
  const refreshed = [];
  const context = vm.createContext({
    $: id => id === '#btnQqChatSend' ? button : input,
    api, qqCurrent: { type: 'private', id: '42' }, qqSending: false, qqDraftVersion: 0,
    qqPendingImages: ['first'], qqPendingFaces: [4], updateQqPendingHint() {},
    loadQqHistory: (...args) => refreshed.push(args), toast: (...args) => notices.push(args),
  });
  vm.runInContext(panelFunction('sendQqMessage'), context);
  return { button, input, notices, refreshed, context, send: () => vm.runInContext('sendQqMessage()', context) };
}

test('QQ send prevents duplicate writes and preserves new text and attachments while switching chats', async () => {
  let finish;
  const requests = [];
  const pending = new Promise(resolve => { finish = resolve; });
  const { button, input, context, refreshed, send } = qqSender((path, options) => {
    requests.push({ path, options });
    return pending;
  });
  const first = send();
  assert.equal(button.disabled, true);
  context.qqCurrent = { type: 'group', id: '43' };
  input.value = '新消息';
  context.qqPendingImages.push('second');
  context.qqPendingFaces.push(8);
  const duplicate = send();
  finish({ ok: true });
  await Promise.all([first, duplicate]);
  assert.equal(requests.length, 1);
  assert.equal(requests[0].path, '/api/qq/chats/private/42/send');
  assert.equal(JSON.stringify(requests[0].options.body), '{"text":"你好","images":["first"],"faces":[4]}');
  assert.equal(input.value, '新消息');
  assert.equal(JSON.stringify(context.qqPendingImages), '["second"]');
  assert.equal(JSON.stringify(context.qqPendingFaces), '[8]');
  assert.deepEqual(refreshed, []);
  assert.equal(button.disabled, false);
});

test('an uncertain QQ send retains the draft and releases the send button', async () => {
  let callCount = 0;
  const { button, input, context, notices, refreshed, send } = qqSender(async () => {
    if (++callCount === 1) throw Object.assign(new Error('NapCat 无响应: send_msg'), { status: 502 });
    if (callCount === 2) return { ok: false };
    return { ok: true };
  });
  await send();
  assert.match(notices[0][0], /发送结果未知，请先查看聊天记录再决定是否重发/);
  assert.equal(callCount, 1);
  assert.equal(input.value, '你好');
  assert.deepEqual(context.qqPendingImages, ['first']);
  assert.deepEqual(context.qqPendingFaces, [4]);
  assert.deepEqual(refreshed, []);
  assert.equal(button.disabled, false);
  await send();
  assert.equal(input.value, '你好');
  assert.match(notices[1][0], /发送结果未知/);
  await send();
  assert.equal(callCount, 3);
  assert.equal(input.value, '');
  assert.deepEqual(refreshed, [[false]]);
});

test('Enter only acts after IME composition in each panel input that handles Enter', () => {
  const calls = [];
  const selectors = ['chatText', 'taskSearch', 'loginToken', 'qqChatText'];
  const handlers = new Map();
  const context = vm.createContext({
    $: id => ({ addEventListener: (_, callback) => handlers.set(id, callback), click: () => calls.push('login') }),
    sendChat: () => calls.push('chat'), loadTasks: async () => calls.push('search'),
    sendQqMessage: () => calls.push('qq'),
  });
  vm.runInContext(selectors.map(id => panelListener(id, 'keydown')).join('\n'), context);
  for (const handler of handlers.values()) {
    handler({ key: 'Enter', isComposing: true });
    handler({ key: 'Enter', isComposing: false, keyCode: 229 });
  }
  assert.deepEqual(calls, []);
  for (const handler of handlers.values()) handler({ key: 'Enter', keyCode: 13 });
  assert.deepEqual(calls, ['chat', 'search', 'login', 'qq']);
});

test('settings require a loaded form and send only changed fields', async () => {
  const requests = [];
  const context = vm.createContext({
    settingsReady: false, settingsSnapshot: {history_turns: 12, llm_chat_model: 'fixture'},
    collectSettings: () => ({history_turns: 15, llm_chat_model: 'fixture'}),
    SET_FIELD_IDS: {}, setVal() {}, toast() {}, renderSettingsStatus() {}, testSettings() {},
    api: async (path, options) => { requests.push({path, options}); return {}; },
  });
  await vm.runInContext(`${panelFunction('saveSettings')}\nsaveSettings();`, context);
  assert.equal(requests.length, 0);
  context.settingsReady = true;
  await vm.runInContext('saveSettings();', context);
  assert.equal(JSON.stringify(requests[0].options.body), '{"history_turns":15}');
});

test('settings save describes the effects of submitted fields', async () => {
  const notices = [];
  const context = vm.createContext({
    settingsReady: true, settingsSnapshot: { history_turns: 12, growth_enabled: false, unused: false },
    collectSettings: () => ({ history_turns: 15, growth_enabled: true, unused: true }),
    SET_FIELD_IDS: {}, setVal() {}, toast: message => notices.push(message), renderSettingsStatus() {}, testSettings() {},
    api: async () => ({ _effects: { history_turns: 'live', growth_enabled: 'restart', unused: 'unused' } }),
  });
  await vm.runInContext(`${panelFunction('saveSettings')}\nsaveSettings();`, context);
  assert.match(notices[0], /即时修改已生效.*需重启.*当前不生效/);
  context.settingsSnapshot = { history_turns: 12, growth_enabled: true, unused: true };
  await vm.runInContext('saveSettings();', context);
  assert.equal(notices[1], '设置已保存并即时生效');
});

test('saving reverted settings restores normalized values without writing', async () => {
  const snapshot = { history_turns: 12 };
  const rendered = [];
  const context = vm.createContext({
    settingsReady: true, settingsSnapshot: snapshot, collectSettings: () => ({ history_turns: null }),
    renderSettingsForm: form => rendered.push(form), toast() {},
    api: async () => assert.fail('A form without changes should not be written'),
  });
  assert.equal(await vm.runInContext(`${panelFunction('saveSettings')}\nsaveSettings();`, context), true);
  assert.deepEqual(rendered, [snapshot]);
});

test('dirty forms survive re-entry and login reload while persona growth and QQ status still load', async () => {
  const requests = [];
  const context = vm.createContext({
    dirtyPages: new Set(['settings', 'persona', 'qqbot']), savingPages: new Set(),
    personaLoading: false, activeIdx: 0, TAB_ORDER: ['settings', 'persona', 'qq'],
    loadGrowth: async () => requests.push('growth'), loadQqStatus: async () => requests.push('qq status'),
    stopLogPolling() {}, stopQrcodePolling: () => false, api: async path => requests.push(path),
  });
  vm.runInContext(`${['loadSettings', 'loadPersonaPage', 'loadQqbot', 'loadQQ', 'activatePage', 'switchTab']
    .map(panelFunction).join('\n')}
    const TAB_LOADERS = { settings: loadSettings, persona: loadPersonaPage, qq: loadQQ };
    switchTab('settings');
    activatePage('persona');
    activatePage('qq');`, context);
  assert.deepEqual(requests, ['growth', 'qq status']);
});

test('editing a draft enables the unload warning until the last draft is discarded', () => {
  const listeners = new Map();
  const beforeUnload = new Map();
  const hints = new Map();
  const reloads = [];
  const context = vm.createContext({
    dirtyPages: new Set(), savingPages: new Set(),
    window: {
      addEventListener: (type, callback) => beforeUnload.set(type, callback),
      removeEventListener: type => beforeUnload.delete(type),
    },
    $: id => ({
      addEventListener: (type, callback) => listeners.set(id + ':' + type, callback),
      classList: { toggle: (_className, hide) => hints.set(id, hide) },
    }),
    reload: page => reloads.push(page),
  });
  vm.runInContext(`${['warnAboutDrafts', 'setDraftDirty', 'watchDraft'].map(panelFunction).join('\n')}
    watchDraft('settings', '#page-settings', 'input', () => reload('settings'));
    watchDraft('qqbot', '#qqbotCard', 'input', () => reload('qqbot'));`, context);
  listeners.get('#page-settings:input')({ target: { matches: () => true, disabled: true } });
  assert.equal(beforeUnload.size, 0);
  listeners.get('#page-settings:input')({ target: { matches: () => true } });
  listeners.get('#qqbotCard:change')({ target: { matches: () => true } });
  assert.equal(hints.get('#settingsDirtyHint'), false);
  const event = { preventDefault() { this.defaultPrevented = true; } };
  beforeUnload.get('beforeunload')(event);
  assert.equal(event.defaultPrevented, true);
  listeners.get('#settingsDirtyHint button:click')();
  assert.equal(beforeUnload.size, 1);
  listeners.get('#qqbotDirtyHint button:click')();
  assert.equal(beforeUnload.size, 0);
  assert.deepEqual(reloads, ['settings', 'qqbot']);
});

test('official QQ save skips the request without a settings snapshot', async () => {
  const requests = [];
  const context = vm.createContext({
    qqbotSnapshot: null, $: () => ({value: '', checked: false}),
    api: async (...args) => requests.push(args), toast() {}, loadQqbot() {},
    loadQqbotStatus() {}, setTimeout() {},
  });
  await vm.runInContext(`${panelFunction('saveQqbotSettings')}\nsaveQqbotSettings();`, context);
  assert.deepEqual(requests, []);
});

test('NapCat status failure replaces the previous online state', async () => {
  const elements = new Map(['qqHint', 'qqConnState', 'napcatProcessStatus', 'napcatProcessPid',
    'napcatProcessError', 'napcatProcessControls', 'qrLoginCard'].map(id => [id, { style: {} }]));
  const badge = { text: '已登录', kind: 'ok' };
  const context = vm.createContext({
    napcatStatusSeq: 0,
    $: selector => elements.get(selector.slice(1)),
    api: async () => { throw new Error('fixture offline'); },
    reasonOf: error => error.message,
    readFailed: reason => `读取失败：${reason}`,
    setVal: (id, value) => { if (elements.has(id)) elements.get(id).value = value; },
    setBadge: (_id, text, kind) => Object.assign(badge, { text, kind }),
  });
  await vm.runInContext(`${panelFunction('loadNapcatStatus')}\nloadNapcatStatus(true);`, context);
  assert.deepEqual(badge, { text: '读取失败', kind: 'err' });
  assert.equal(elements.get('qqConnState').value, '未知');
  assert.match(elements.get('qqHint').textContent, /fixture offline/);
});

test('failed approval reload clears stale rows and shows the failure in place', async () => {
  const rows = { textContent: '旧的待审批操作', setAttribute() {}, removeAttribute() {} };
  const state = { textContent: '', dataset: {}, classList: { add() {}, remove() {} } };
  const context = vm.createContext({
    $: id => ({ '#apprStatus': { value: '' }, '#apprRows': rows, '#apprEmpty': state })[id],
    api: async () => { throw new Error('测试网络失败'); },
    AbortController,
    reasonOf: error => error.message,
    readFailed: reason => `读取失败：${reason}`,
    listReads: new WeakMap(),
  });
  const helper = source.includes('async function readPanelList(') ? panelFunction('readPanelList') : '';
  await vm.runInContext(`${helper}\n${panelFunction('loadApprovals')}\nloadApprovals();`, context);
  assert.equal(rows.textContent, '');
  assert.equal(state.textContent, '读取失败：测试网络失败');
});

test('a first log read distinguishes a failed response from an empty log', async () => {
  const content = { textContent: '' };
  const state = { textContent: '' };
  const context = vm.createContext({
    $: id => id === '#logContent' ? content : state,
    currentTab: 'logs', logKind: 'run', logSeq: 0, logPending: false,
    logRenderedKind: null, logReadTime: '', logAuthorizationBlocked: false,
    logPoller: {}, AbortSignal, readFailed: reason => `读取失败：${reason}`,
    reasonOf: error => error.message, toast() {}, api: async () => ({}),
  });
  const loading = vm.runInContext(`${panelFunction('loadLogs')}\nloadLogs();`, context);
  assert.equal(state.textContent, '正在读取日志…');
  await loading;
  assert.match(state.textContent, /读取失败/);
  assert.equal(content.textContent, '');
  context.api = async () => ({ lines: '' });
  await vm.runInContext('loadLogs();', context);
  assert.equal(state.textContent, '');
  assert.equal(content.textContent, '（暂无日志）');
});

test('a poll deadline marks retained logs as stale while a cancelled poll stays silent', async () => {
  const content = { textContent: '' };
  const state = { textContent: '' };
  const timers = new Map();
  let nextTimer = 0;
  let first = true;
  const context = vm.createContext({
    $: id => id === '#logContent' ? content : state,
    currentTab: 'logs', logKind: 'run', logSeq: 0, logPending: false,
    logRenderedKind: null, logReadTime: '', logAuthorizationBlocked: false,
    logPoller: {}, document: { hidden: false }, AbortController, AbortSignal, DOMException,
    setTimeout: (callback, delay) => { const id = ++nextTimer; timers.set(id, { callback, delay }); return id; },
    clearTimeout: id => timers.delete(id), readFailed: reason => `读取失败：${reason}`,
    reasonOf: error => error.message,
    api: async (_path, { signal }) => {
      if (first) { first = false; return { lines: 'fixture log' }; }
      return new Promise((resolve, reject) => signal.addEventListener('abort', () => reject(signal.reason)));
    },
  });
  function fireTimer(delay) {
    const [id, { callback }] = [...timers].find(([, timer]) => timer.delay === delay);
    timers.delete(id);
    return callback();
  }
  const start = () => vm.runInContext('logPoller = startPoller({ fn: signal => loadLogs({ background: true, signal }), intervalMs: 5000 });', context);
  await vm.runInContext(`${panelFunction('startPoller')}\n${panelFunction('loadLogs')}\nloadLogs();`, context);
  start();
  const timedOut = fireTimer(5000);
  fireTimer(10000);
  await timedOut;
  assert.equal(content.textContent, 'fixture log');
  assert.match(state.textContent, /自动刷新失败：请求超时（显示 \d{2}:\d{2}:\d{2} 读取的日志）/);
  const cancelled = fireTimer(5000);
  vm.runInContext('logPoller.stop();', context);
  await cancelled;
  assert.match(state.textContent, /自动刷新失败：请求超时/);
  assert.equal(context.logPending, false);
});

test('invalid QR data clears an old image and never starts a login poll', () => {
  const container = { textContent: '', replaceChildren() { assert.fail('unexpected QR image'); } };
  const status = { textContent: '' };
  const context = vm.createContext({
    $: id => id === '#qrcodeContainer' ? container : status,
    document: { createElement: () => assert.fail('unexpected QR image') },
    syncQrcodeButtons() {},
    startPoller: () => assert.fail('unexpected login poll'),
  });
  vm.runInContext(`${panelFunction('renderQrcode')}\nrenderQrcode('data:image/jpeg;base64,AAAA');`, context);
  assert.equal(container.textContent, '二维码数据异常');
  assert.match(status.textContent, /重新获取/);
});

test('approval IDs stay within a single endpoint segment', async () => {
  const requests = [];
  const context = vm.createContext({
    api: async path => requests.push(path), toast() {}, loadApprovals: async () => {},
  });
  await vm.runInContext(`${panelFunction('decideApproval')}\ndecideApproval('case/2026 #1', 'approve');`, context);
  assert.deepEqual(requests, ['/api/approvals/case%2F2026%20%231/decide']);
});

test('history keeps the transcript and renders the same structured segments as QQ chat', () => {
  function node(text = '') {
    return {
      textContent: text, children: [], appendChild(child) { this.children.push(child); },
      get readableText() { return this.textContent + this.children.map(child => child.readableText).join(''); },
    };
  }
  const context = vm.createContext({
    document: { createElement: () => node(), createTextNode: node },
    HISTORY_ORIGIN_LABELS: new Map(), QQ_FACE_EMOJI: { 4: '😏' },
    segments: [{ type: 'text', text: '你好' }, { type: 'placeholder', label: '[语音]' },
      { type: 'face', id: '4' }, { type: 'face', id: '123' }, { type: 'at', qq: '456' }, { type: 'reply' }],
  });
  const helpers = source.includes('function renderSegments(') ? panelFunction('renderSegments') : '';
  const [history, qq] = vm.runInContext(`${helpers}\n${panelFunction('historyBubble')}\n${panelFunction('buildQqBubble')}
    [historyBubble({ role: 'user', sender_name: '朋友', content: '你好', segments }),
      buildQqBubble({ sender_name: '朋友', segments })];`, context);
  assert.equal(history.children.slice(1).map(child => child.readableText).join(''), '你好[语音]😏[表情123]@456 ↩ 回复了一条消息');
  assert.equal(qq.children.slice(1).map(child => child.readableText).join(''), '你好[语音]😏[表情123]@456 ↩ 回复了一条消息');
});

test('reduced motion renders status counters immediately', () => {
  const counter = { dataset: { count: '1234' }, textContent: '' };
  const context = vm.createContext({
    document: { querySelectorAll: () => [counter] },
    reduceMotion: () => true, performance: { now: () => 0 },
    requestAnimationFrame: () => assert.fail('unexpected animation frame'),
  });
  vm.runInContext(`${panelFunction('countUp')}\ncountUp();`, context);
  assert.equal(counter.textContent, (1234).toLocaleString());
});

test('status distinguishes disabled sandbox, unknown counts, and real zeroes', async () => {
  const elements = new Map();
  const $ = id => {
    if (!elements.has(id)) elements.set(id, { innerHTML: '', textContent: '', dataset: {}, children: [],
      classList: { remove() {} }, appendChild(child) { this.children.push(child); } });
    return elements.get(id);
  };
  const context = vm.createContext({ $,
    api: async () => ({ services: { napcat: { connected: true }, qdrant: { available: true },
      sandbox: { enabled: false, available: false } }, data: { archived_messages: 0 }, guardrails: {} }),
    document: { createElement: () => $('card-' + $('#statusGrid').children.length), querySelector: () => null },
    runtimeMetricsEpoch: 0, storyFacts: {}, loadRuntimeAuxMetrics() {}, renderGuardrailBanner() {},
    syncStory() {}, renderUsageMetrics() {}, countUp() {}, revealSeen() {},
  });
  const helpers = ['statusCount', 'statusCountHtml'].filter(name => source.includes(`function ${name}(`));
  await vm.runInContext(`${['esc', 'setBasicHealth', ...helpers, 'loadStatus'].map(panelFunction).join('\n')}\nloadStatus();`, context);
  assert.match($('#statusGrid').children[3].innerHTML, /未启用/);
  assert.equal($('#metricBasic').dataset.health, 'good');
  assert.match($('#shKpis').innerHTML, /<b>—<\/b><span>记忆条目/);
  assert.match($('#shKpis').innerHTML, /<b data-count='0'>0<\/b><span>已归档消息/);
  assert.equal($('#resMemories').textContent, '—');
});

test('a second table read cancels the first and only the newest read can clear busy state', async () => {
  const pending = [];
  const attrs = new Map();
  const rows = {
    setAttribute: (key, value) => attrs.set(key, value), removeAttribute: key => attrs.delete(key),
  };
  const state = { textContent: 'empty', dataset: {}, classList: { remove() {} } };
  const context = vm.createContext({ rows, state, AbortController, listReads: new WeakMap(),
    api: (url, options) => new Promise(resolve => pending.push({ resolve, signal: options?.signal })),
  });
  const older = vm.runInContext(`${panelFunction('readPanelList')}\nreadPanelList(rows, state, '/first');`, context);
  const newer = vm.runInContext(`readPanelList(rows, state, '/second');`, context);
  assert.equal(pending[0].signal.aborted, true);
  pending[0].resolve(['old']);
  assert.equal(await older, null);
  assert.equal(attrs.get('aria-busy'), 'true');
  pending[1].resolve(['new']);
  assert.deepEqual(await newer, ['new']);
  assert.equal(attrs.has('aria-busy'), false);
});

test('horizontal table gestures stay in the table scroll region', () => {
  const attached = {};
  const region = { scrollWidth: 850, clientWidth: 500, addEventListener: (name, fn) => { attached[name] = fn; } };
  const context = vm.createContext({ region });
  const helper = source.includes('function bindTableScroll(') ? panelFunction('bindTableScroll') : '';
  vm.runInContext(`${helper}\n${helper ? 'bindTableScroll(region);' : ''}`, context);
  let stopped = 0;
  attached.wheel?.({ deltaX: 30, deltaY: 0, stopPropagation: () => stopped++ });
  attached.wheel?.({ deltaX: 0, deltaY: 30, stopPropagation: () => stopped++ });
  assert.equal(stopped, 1);
});

test('trash uses the server cursor and appends the next page in deletion order', async () => {
  const paths = [];
  const pages = [
    { items: [{ id: 'b' }], has_more: true, next_cursor: { before_deleted_at: 100, before_id: 'b' }, can_manage: true },
    { items: [{ id: 'a' }], has_more: false, next_cursor: null, can_manage: true },
  ];
  const more = { disabled: false, classList: { add() {}, toggle() {} } };
  const box = { entries: [], replaceChildren(page) { this.entries = page.entries; }, appendChild(page) { this.entries.push(...page.entries); } };
  const context = vm.createContext({
    AbortController, URLSearchParams, historyChannel: 'qq:group:1', historyTrashOpen: true,
    historyTrashCursor: null, historyCanManage: false, historyOldestTs: 0, historyMessageRequest: null,
    $: id => id === '#btnHistoryMore' ? more : box, syncHistoryTrashToggle() {},
    document: { createDocumentFragment: () => ({ entries: [], appendChild(item) { this.entries.push(item); } }) },
    historyBubble: (item, options) => `${item.id}/${options.channel}/${options.trash}/${options.canManage}`,
    api: async path => { paths.push(path); return pages.shift(); },
  });
  await vm.runInContext(`${panelFunction('loadHistoryMessages')}\nloadHistoryMessages(false);`, context);
  await vm.runInContext('loadHistoryMessages(true);', context);
  assert.deepEqual(paths, ['/api/message-trash?channel_key=qq%3Agroup%3A1',
    '/api/message-trash?channel_key=qq%3Agroup%3A1&before_deleted_at=100&before_id=b']);
  assert.deepEqual(box.entries, ['b/qq:group:1/true/true', 'a/qq:group:1/true/true']);
});

test('restoring a trash row prevents a concurrent purge and releases both controls', async () => {
  const requests = [];
  let finish;
  const buttons = [{ disabled: false }, { disabled: false }];
  const context = vm.createContext({
    historyChannel: 'qq:group:1', historyCanManage: true, historyWrites: new Map(),
    actions: { querySelectorAll: () => buttons },
    api: (path, options) => { requests.push([path, JSON.parse(JSON.stringify(options))]); return new Promise(resolve => { finish = resolve; }); },
    runForget: () => assert.fail('cannot purge while restoring'),
    loadHistory() {}, loadHistoryMessages() {}, toast() {},
  });
  const writing = vm.runInContext(`${panelFunction('writeHistoryTrash')}\nwriteHistoryTrash(historyChannel, 'msg-1', 'restore', actions);`, context);
  assert.equal(buttons.every(button => button.disabled), true);
  await vm.runInContext("writeHistoryTrash(historyChannel, 'msg-1', 'purge', actions);", context);
  finish({ messages: 1 });
  await writing;
  assert.equal(buttons.every(button => !button.disabled), true);
  assert.deepEqual(requests, [['/api/message-trash/restore', {
    method: 'POST', body: { channel_key: 'qq:group:1', message_ids: ['msg-1'] },
  }]]);
});

test('a successful forget discloses the chat log retention', async () => {
  const feedback = { textContent: '' };
  const notices = [];
  const context = vm.createContext({
    window: { confirm: () => true }, uiConfirm: async () => true, $: () => feedback,
    api: async () => ({ messages: 1, memories: 1, experiences: 1, growth_items: 0 }),
    toast: (message) => notices.push(message), loadMemories() {},
  });
  await vm.runInContext(`${panelFunction('runForget')}\nrunForget('qq:group:1', ['msg-1']);`, context);
  assert.match(feedback.textContent, /消息 1 条/);
  assert.match(feedback.textContent, /聊天日志.*保留期/);
  assert.match(notices[0], /聊天日志.*保留期/);
});
