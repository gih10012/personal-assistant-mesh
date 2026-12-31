import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { registerHooks, stripTypeScriptTypes } from 'node:module';
import test from 'node:test';

registerHooks({ resolve(specifier, context, next) {
  return next(specifier === './Protocol' ? './Protocol.ts' : specifier, context);
} });
const { rescueSnapshot } = await import('../entry/src/main/ets/core/RescueStatus.ts');
const source = name => readFileSync(new URL('../entry/src/main/ets/' + name + '.ets', import.meta.url), 'utf8');
function runMethods(name, start, end, mocks) {
  const src = source(name);
  const methods = src.slice(src.indexOf(start), src.indexOf(end));
  return new Function(...Object.keys(mocks), stripTypeScriptTypes('class Page {\n' + methods + '\n}') +
    '\nreturn Page;')(...Object.values(mocks));
}

const op = '2'.repeat(32);
function device(node = 'phone') {
  const config = { format: 'mesh-phone-client/1', authority_id: 'authority', session_id: node + '-session',
    mesh_id: 'mesh', node_id: node, resource_url: 'https://fixture.invalid/phone/node' };
  const row = {
    kind: 'rescue', label: '书房电脑', state: 'active', generation: 1, pending: 1, previous_pending: 0,
    connection: 'connected', links: [{ kind: 'wifi', last_used: true, latency_ms: 4.9, throughput_bps: 1030000,
      stability: 0.8 }],
    capabilities: [{ capability: 'file.read', usable: 1, total: 2, verified: 2, granted: 1 }],
    file: { state: 'partial', size: 100, offset: 20, operation_id: op, selection_reason: 'path_changed' },
    receipt: { capability: 'device.query', operation_id: '3'.repeat(32), state: 'unknown', handoff: 'taken_over' }
  };
  const reply = { format: 'mesh-interactive-node/1', mesh_id: 'mesh', rescue: { format: 'amita-phone-rescue/1',
    node_id: node, authority_id: config.authority_id, session_id: config.session_id, ttl_ms: 15000, devices: [row] } };
  const state = { calls: [], now: 100000, config, reply, row };
  const Client = runMethods('platform/WorkClient', '  async readRescueStatus(', '  async bindBootstrap(',
    { rescueSnapshot, Date: { now: () => state.now } });
  state.work = Object.assign(new Client(), {
    foreground: true, connected: true, closed: false, rescueGeneration: 0, state: { presence_expires_at: 130 },
    now: () => Math.floor(state.now / 1000), chatConfiguration: () => state.config,
    exchange: async (action, args) => { state.calls.push({ action, args }); state.now += 70; return state.reply; }
  });
  const timers = new Map();
  const Panel = runMethods('pages/RescuePanel', '  private serial:', '  @Builder', {
    setTimeout: (fn, ttl) => { timers.set(fn, ttl); return fn; }, clearTimeout: fn => timers.delete(fn)
  });
  state.panel = Object.assign(new Panel(), { cards: [], read: () => state.work.readRescueStatus() });
  state.timers = timers;
  return state;
}

test('each device requests only its original session, renders the receipt and expires the snapshot', async () => {
  for (const name of ['phone', 'pad']) {
    const { calls, panel, timers } = device(name);
    await panel.refresh();
    assert.deepEqual(calls, [{ action: 'mesh_rescue_status', args: { session_id: name + '-session' } }]);
    assert.equal(panel.loading, false);
    const card = panel.cards[0];
    assert.equal(card.label, '书房电脑');
    assert.equal(card.online, true);
    assert.match(card.status, /临时成员.*在线/);
    assert.match(card.details, /已授权 1 · 可用 1/);
    assert.match(card.details, /Wi-Fi（最近使用） · 5 ms · 1.03 Mbps · 成功率 80%/);
    assert.match(card.details, /20\/100 字节.*尚未交付/);
    assert.match(card.details, /已切换路径/);
    assert.match(card.details, /等待回执/);
    assert.match(card.details, /新租约已接手/);
    assert.ok(card.details.includes(op));
    assert.deepEqual([...timers.values()], [14930]);
    timers.keys().next().value();
    assert.deepEqual(panel.cards, []);
    assert.equal(timers.size, 0);
    assert.match(panel.hint, /过期/);
    assert.equal(calls.length, 1);
  }
});

test('no stale success on unsupported old response, malformed data, revoked permission, network or identity loss', async () => {
  for (const change of [
    s => { delete s.reply.rescue; }, s => { s.reply.mesh_id = 'other'; },
    s => { s.reply.rescue.authority_id = 'other'; }, s => { s.reply.rescue.node_id = 'tablet'; },
    s => { s.reply.rescue.session_id = 'tablet-session'; }, s => { s.reply.rescue.ttl_ms = 30; },
    s => { s.reply.rescue.ttl_ms = 16000; }, s => { s.reply.rescue.devices.push(s.row); },
    s => { s.row.device_id = 'private'; }, s => { s.row.links[0].kind = 'unexpected'; },
    s => { s.row.links[0].latency_ms = -1; }, s => { s.row.file.offset = 101; },
    s => { s.row.label = '../path'; }, s => { s.row.receipt.command = 'private'; },
    s => { s.row.capabilities[0].granted = 0; }, s => { s.row.file.state = 'finished'; },
    s => { s.work.exchange = async () => { throw new Error('HTTP 403 private'); }; },
    s => { s.work.exchange = async () => { throw new Error('network failure'); }; },
    s => { s.work.foreground = false; }, s => { s.work.connected = false; },
    s => { s.work.closed = true; }, s => { s.now = 130000; }
  ]) {
    const state = device();
    await state.panel.refresh();
    assert.equal(state.panel.cards.length, 1);
    change(state);
    await state.panel.refresh();
    assert.deepEqual(state.panel.cards, []);
    assert.equal(state.timers.size, 0);
    assert.match(state.panel.hint, /暂时无法查看/);
    assert.doesNotMatch(state.panel.hint, /private/);
  }
});

test('a stale request cannot restore data after background, route change or a new foreground request', async () => {
  for (const action of ['hide', 'replace', 'refresh', 'logout', 'reconnect']) {
    const state = device();
    let resolve;
    state.work.exchange = () => new Promise(done => { resolve = done; });
    const old = state.panel.refresh();
    if (action === 'hide') { state.panel.aboutToDisappear(); }
    if (action === 'replace') { state.config = { ...state.config, resource_url: 'https://other.invalid/phone/node' }; }
    if (action === 'logout') { state.work.foreground = false; }
    if (action === 'reconnect') {
      const Visibility = runMethods('platform/WorkClient', '  setForeground(', '  refresh(): void', {});
      Object.assign(state.work, { native: { setForeground() {} }, publish() {}, tick() {} });
      Visibility.prototype.setForeground.call(state.work, false);
      Visibility.prototype.setForeground.call(state.work, true);
    }
    if (action === 'refresh') {
      state.work.exchange = async () => { throw new Error('HTTP 401'); };
      await state.panel.refresh();
    }
    resolve(state.reply);
    await old;
    assert.equal(state.panel.loading, false);
    assert.deepEqual(state.panel.cards, []);
    assert.equal(state.timers.size, 0);
  }
});

test('a retired member has no usable route, and no fabricated transfer or receipt', async () => {
  const state = device();
  Object.assign(state.row, { kind: 'formal', state: 'left', generation: 2, connection: 'stopped',
    capabilities: [], links: [], file: null, receipt: null, pending: 0, previous_pending: 1 });
  await state.panel.refresh();
  const card = state.panel.cards[0];
  assert.equal(card.online, false);
  assert.match(card.status, /正式成员.*已退网/);
  assert.match(card.details, /历史代次待核对 1/);
  assert.doesNotMatch(card.details, /Wi-Fi|文件/);
  state.panel.aboutToDisappear();
  assert.deepEqual(state.panel.cards, []);
  assert.equal(state.timers.size, 0);
});
