import assert from 'node:assert/strict';
import { after, test } from 'node:test';
import React, { act } from 'react';
import TestRenderer from 'react-test-renderer';
import { createServer } from 'vite';

globalThis.IS_REACT_ACT_ENVIRONMENT = true;
const windowMock = new EventTarget();
Object.assign(windowMock, { location: new URL('https://example.test/'), setTimeout, clearTimeout });
globalThis.window = windowMock;
const storage = new Map();
globalThis.sessionStorage = {
  getItem: key => storage.get(key) ?? null,
  setItem: (key, value) => storage.set(key, value),
  removeItem: key => storage.delete(key),
};
globalThis.localStorage = globalThis.sessionStorage;

const server = await createServer({ server: { middlewareMode: true }, appType: 'custom', optimizeDeps: { noDiscovery: true } });
after(() => server.close());
const { getApiBase, getWsBase, setAdminKey } = await server.ssrLoadModule('/src/api.ts');
const { default: TypewriterText } = await server.ssrLoadModule('/src/components/TypewriterText.tsx');
const { default: CostDashboard } = await server.ssrLoadModule('/src/components/CostDashboard.tsx');
const { default: ChatView } = await server.ssrLoadModule('/src/components/ChatView.tsx');
const { default: JobsView } = await server.ssrLoadModule('/src/components/JobsView.tsx');
const { ViewErrorBoundary } = await server.ssrLoadModule('/src/App.tsx');
const { reconcileHistory } = await server.ssrLoadModule('/src/chatHistory.ts');

const deferred = () => {
  let resolve, reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
};
const json = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
const flush = () => new Promise(resolve => setImmediate(resolve));
const text = renderer => JSON.stringify(renderer.toJSON());

test('view boundary reports a crash and displays an accessible fallback', async () => {
  const requests = [];
  globalThis.fetch = (url, init) => { requests.push({ url, init }); return Promise.resolve(json({ logged: true })); };
  const BrokenView = () => { throw new Error('test view failure'); };
  const originalError = console.error;
  console.error = () => {};
  let renderer;
  try {
    await act(async () => { renderer = TestRenderer.create(React.createElement(ViewErrorBoundary, null, React.createElement(BrokenView))); });
  } finally {
    console.error = originalError;
  }
  assert.match(text(renderer), /Unable to load this view/);
  assert.equal(renderer.root.findByProps({ role: 'alert' }).type, 'div');
  assert.equal(requests.length, 1);
  assert.match(requests[0].url, /\/api\/doctor\/ui-crash$/);
  const body = JSON.parse(requests[0].init.body);
  assert.match(body.message, /test view failure/);
  assert.match(body.component_stack, /BrokenView/);
  await act(async () => renderer.unmount());
});

test('same-origin proxy URLs and explicit Vite development port', () => {
  assert.equal(getApiBase(), 'https://example.test');
  assert.equal(getWsBase(), 'wss://example.test');
  window.location = new URL('http://localhost:5173/');
  assert.equal(getApiBase(), 'http://localhost:8000');
  assert.equal(getWsBase(), 'ws://localhost:8000');
  window.location = new URL('https://example.test/');
});

test('typewriter reveals at the requested rate, resets, snaps and calls back once', async () => {
  let nextId = 0;
  const frames = new Map();
  globalThis.requestAnimationFrame = cb => { frames.set(++nextId, cb); return nextId; };
  globalThis.cancelAnimationFrame = id => frames.delete(id);
  const frame = async now => {
    const callbacks = [...frames.values()];
    frames.clear();
    await act(async () => callbacks.forEach(cb => cb(now)));
  };
  let caught = 0;
  let renderer;
  const props = { text: 'abcd', active: true, charsPerSecond: 10, onCaughtUp: () => caught++ };
  await act(async () => { renderer = TestRenderer.create(React.createElement(TypewriterText, props)); });
  await frame(100);
  await frame(200);
  assert.match(text(renderer), /"a"/);
  await frame(500);
  assert.match(text(renderer), /"abcd"/);
  assert.equal(caught, 1);
  await act(async () => renderer.update(React.createElement(TypewriterText, { ...props, text: 'xy' })));
  assert.doesNotMatch(text(renderer), /xy/);
  await act(async () => renderer.update(React.createElement(TypewriterText, { ...props, text: 'xy', active: false })));
  assert.match(text(renderer), /xy/);
  assert.equal(frames.size, 0);
  await act(async () => renderer.unmount());
});

test('cost polling uses UI credentials, does not overlap and retains data after failure', async t => {
  setAdminKey('ui-admin');
  const nativeSetTimeout = globalThis.setTimeout;
  const nativeClearTimeout = globalThis.clearTimeout;
  const timers = new Map();
  let timerId = 0;
  globalThis.setTimeout = (fn, delay, ...args) => {
    if (delay !== 20) return nativeSetTimeout(fn, delay, ...args);
    const id = --timerId;
    timers.set(id, fn);
    return id;
  };
  globalThis.clearTimeout = id => {
    if (typeof id === 'number' && id < 0) timers.delete(id);
    else nativeClearTimeout(id);
  };
  t.after(() => { globalThis.setTimeout = nativeSetTimeout; globalThis.clearTimeout = nativeClearTimeout; });
  const pending = [];
  globalThis.fetch = (url, init) => {
    const d = deferred();
    init.signal.addEventListener('abort', () => d.reject(new DOMException('Aborted', 'AbortError')), { once: true });
    pending.push({ url, init, ...d });
    return d.promise;
  };
  let renderer;
  await act(async () => { renderer = TestRenderer.create(React.createElement(CostDashboard, { refreshSeconds: 0.02 })); await flush(); });
  assert.equal(pending.length, 4);
  assert.equal(pending[0].init.headers['X-API-Key'], 'ui-admin');
  assert.equal(pending[0].init.headers['X-ZenSynora-UI'], '1');
  assert.equal(timers.size, 0);
  assert.equal(pending.length, 4);
  await act(async () => {
    pending[0].resolve(json({ total_cost_usd: 2, total_prompt_tokens: 4, total_completion_tokens: 5, tracked_months: [] }));
    pending.slice(1, 4).forEach(p => p.resolve(json({ rows: [] })));
    await flush();
  });
  assert.match(text(renderer), /\$2.00/);
  await act(async () => {
    const callbacks = [...timers.values()];
    timers.clear();
    callbacks.forEach(fn => fn());
    await flush();
  });
  assert.equal(pending.length, 8);
  await act(async () => {
    pending[4].resolve(json({ detail: 'Denied' }, 403));
    pending.slice(5, 8).forEach(p => p.resolve(json({ rows: [] })));
    await flush();
  });
  assert.match(text(renderer), /Denied/);
  assert.match(text(renderer), /\$2.00/);
  assert.equal(renderer.root.findByProps({ role: 'alert' }).type, 'div');
  await act(async () => { setAdminKey('new-key'); await flush(); });
  assert.equal(pending.length, 12);
  assert.equal(pending[8].init.headers['X-API-Key'], 'new-key');
  await act(async () => renderer.unmount());
  assert.equal(pending[8].init.signal.aborted, true);
  setAdminKey('');
});

test('history reconciliation respects streaming, updates and deletions', () => {
  const message = (id, value) => ({ id, channel_id: 'one', role: 'agent', sender: 'a', text: value, meta: {}, created: 1 });
  const result = reconcileHistory([message(1, 'old'), message(2, 'delete')], [
    { type: 'stream_start', message: message(1, '') },
    { type: 'chunk', id: 1, text: 'partial' },
    { type: 'stream_end', id: 1, text: 'complete', meta: { model: 'm' } },
    { type: 'messages_deleted', ids: [2] },
    { type: 'message', message: message(3, 'new') },
    { type: 'message', message: message(3, 'new') },
  ]);
  assert.deepEqual(result.map(m => [m.id, m.text]), [[1, 'complete'], [3, 'new']]);
  assert.equal(result[0].meta.streaming, false);
  const partial = { ...message(4, ''), meta: { streaming: true } };
  const current = [{ ...partial, text: 'already received' }];
  const merged = reconcileHistory([partial], [], current);
  assert.equal(merged[0].text, 'already received');
  assert.equal(reconcileHistory([message(5, 'complete')], [{ type: 'chunk', id: 5, text: 'late' }])[0].text, 'complete');
});

test('job selection aborts its owned run and review requests', async () => {
  const pending = [];
  const job = id => ({ id, name: `Job ${id}`, agent: 'default', schedule: 'manual', enabled: true,
    last_status: '', prompt: '', created_by: '', next_run: null, last_run: null });
  globalThis.fetch = (url, init) => {
    if (url.endsWith('/api/jobs')) return Promise.resolve(json({ jobs: [job('one'), job('two')] }));
    if (url.endsWith('/api/models')) return Promise.resolve(json({ default: { provider: '', model: '' }, providers: [] }));
    const d = deferred();
    pending.push({ url, init, ...d });
    return d.promise;
  };
  let renderer;
  await act(async () => { renderer = TestRenderer.create(React.createElement(JobsView, { agents: [], channels: [] })); });
  await act(async () => { await flush(); });
  const tiles = () => renderer.root.findAll(node => node.type === 'article' && node.props.className?.startsWith('job-tile '));
  await act(async () => { tiles()[0].props.onClick(); });
  assert.equal(pending.length, 2);
  await act(async () => { tiles()[1].props.onClick(); });
  assert.equal(pending.length, 4);
  assert.ok(pending.slice(0, 2).every(p => p.init.signal.aborted));
  await act(async () => {
    pending[0].resolve(json({ detail: 'obsolete request' }, 403));
    pending[1].resolve(json({ reviews: [] }));
    await flush();
  });
  assert.doesNotMatch(text(renderer), /obsolete request/);
  await act(async () => renderer.unmount());
  assert.ok(pending.slice(2).every(p => p.init.signal.aborted));
});

test('chat replays live messages over history and ignores obsolete channel requests', async () => {
  const histories = [];
  globalThis.fetch = (url, init) => {
    if (url.endsWith('/api/ws-ticket')) return Promise.resolve(json({ ticket: 'ticket' }));
    const d = deferred();
    histories.push({ url, init, ...d });
    return d.promise;
  };
  const sockets = [];
  class Socket {
    static OPEN = 1;
    readyState = 1;
    constructor() { sockets.push(this); }
    send() {}
    close() { this.readyState = 3; }
    open() { this.onopen(); }
    message(event) { this.onmessage({ data: JSON.stringify(event) }); }
  }
  globalThis.WebSocket = Socket;
  const channel = id => ({ id, name: id, kind: 'channel', topic: '', members: [], reply_mode: 'lead' });
  const msg = (id, channelId, value) => ({ id, channel_id: channelId, role: 'user', sender: 'user', text: value, meta: {}, created: 1 });
  const props = { channelId: 'one', agents: [], onChannelChanged: () => {}, onOpenSettings: () => {} };
  let renderer;
  await act(async () => { renderer = TestRenderer.create(React.createElement(ChatView, props)); });
  await act(async () => { await flush(); sockets[0].open(); });
  await act(async () => {
    sockets[0].message({ type: 'message', message: msg(2, 'one', 'live message') });
    histories[1].resolve(json({ channel: channel('one'), messages: [msg(1, 'one', 'old message')] }));
    await flush();
    histories[0].resolve(json({ channel: channel('one'), messages: [msg(9, 'one', 'stale initial')] }));
    await flush();
  });
  assert.match(text(renderer), /old message/);
  assert.match(text(renderer), /live message/);
  assert.doesNotMatch(text(renderer), /stale initial/);
  await act(async () => {
    sockets[0].onclose();
    await new Promise(r => setTimeout(r, 1050));
    await flush();
    sockets[1].open();
  });
  await act(async () => { renderer.update(React.createElement(ChatView, { ...props, channelId: 'two' })); });
  await act(async () => {
    await flush();
    sockets[2].open();
    histories[4].resolve(json({ channel: channel('two'), messages: [msg(3, 'two', 'new channel')] }));
    await flush();
    histories[2].resolve(json({ channel: channel('one'), messages: [msg(4, 'one', 'stale channel')] }));
    await flush();
  });
  assert.equal(histories[2].init.signal.aborted, true);
  assert.match(text(renderer), /new channel/);
  assert.doesNotMatch(text(renderer), /stale channel/);
  assert.equal(renderer.root.findByProps({ 'aria-label': 'Message' }).type, 'textarea');
  assert.equal(renderer.root.findByProps({ 'aria-label': 'Clear this channel' }).type, 'button');
  await act(async () => renderer.unmount());
});
