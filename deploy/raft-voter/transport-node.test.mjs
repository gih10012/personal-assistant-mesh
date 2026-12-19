import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { once } from 'node:events';
import { mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { createServer as httpsServer } from 'node:https';
import { createServer as tcpServer } from 'node:net';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';
import { envelope, exchangeRequest, verifyExchange } from './protocol.mjs';
import { nodeTransport } from './transport-node.mjs';

test('an exchange POST is sent once after one of the resolved addresses completes trusted TLS', async t => {
  const hostname = 'pages-witness.invalid', unrelatedHost = 'other-peer.invalid';
  const dir = mkdtempSync(join(tmpdir(), 'amita-raft-tls-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const certPath = join(dir, 'cert.pem'), keyPath = join(dir, 'key.pem');
  execFileSync('openssl', ['req', '-x509', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:P-256', '-noenc',
    '-days', '1', '-subj', `/CN=${hostname}`, '-addext', `subjectAltName=DNS:${hostname}`,
    '-keyout', keyPath, '-out', certPath], { stdio: 'pipe' });
  const cert = readFileSync(certPath), key = readFileSync(keyPath);

  const received = [], idle = { format: 'amita-raft-exchange-result/1', packet: null, ack: null };
  let mode = 'ready', stalled;
  const server = httpsServer({ cert, key }, async (request, response) => {
    const chunks = [];
    for await (const chunk of request) chunks.push(chunk);
    received.push({ method: request.method, path: request.url, host: request.headers.host, sni: request.socket.servername,
      body: Buffer.concat(chunks).toString() });
    if (mode === 'redirect') response.writeHead(307, { location: '/raft/exchange' }).end();
    else if (mode === 'oversize') response.end(' '.repeat(49153));
    else if (mode === 'stall') {
      stalled = once(response, 'close');
      response.writeHead(200, { 'content-type': 'application/json' }).write(' ');
    } else response.end(JSON.stringify(idle));
  });
  t.after(() => { server.close(); server.closeAllConnections(); });
  server.listen(0, '::1');
  await once(server, 'listening');
  const port = server.address().port;

  const silentSockets = [];
  const silent = tcpServer(socket => {
    silentSockets.push({ socket, closed: once(socket, 'close') });
    socket.resume(); // Accept TCP and read the ClientHello without replying.
  });
  t.after(() => { silent.close(); for (const { socket } of silentSockets) socket.destroy(); });
  silent.listen(port, '127.0.0.1');
  await once(silent, 'listening');
  const silentAddress = { address: '127.0.0.1', family: 4 }, workingAddress = { address: '::1', family: 6 };
  const lookup = async (name, options) => {
    assert.equal(name, hostname); assert.deepEqual(options, { all: true });
    return [silentAddress, workingAddress];
  };
  const config = { group: 'test', scope: 'exchange', member: 1, links: { 2: 'a'.repeat(64), 3: 'b'.repeat(64) },
    peers: { 2: `https://${unrelatedHost}/raft/peer`, 3: `https://${hostname}:${port}/raft/exchange` } };
  const original = await exchangeRequest(config, 3, await envelope(config, 19, [8, 8, 16, 3, 24, 1]), null, Date.now());
  const send = nodeTransport(config, [hostname], { lookup, ca: cert });
  assert.deepEqual(await send(original), idle);
  assert.deepEqual(received, [{ method: 'POST', path: '/raft/exchange', host: `${hostname}:${port}`, sni: hostname,
    body: JSON.stringify(original) }]);
  const verified = await verifyExchange({ group: config.group, scope: config.scope, member: 3,
    peers: { 1: 'accept_exchange' }, links: { 1: config.links[3] } }, JSON.parse(received[0].body), Date.now());
  assert.equal(verified.header.from, 1);
  assert.equal(silentSockets.length, 1, 'the silent losing address accepted TCP');
  await silentSockets[0].closed;

  await assert.rejects(nodeTransport(config, [hostname], { lookup: async () => [workingAddress] })(original),
    /self.signed certificate/i);
  const wrongHost = { ...config, peers: { ...config.peers, 3: `https://other-pages.invalid:${port}/raft/exchange` } };
  await assert.rejects(nodeTransport(wrongHost, ['other-pages.invalid'], { lookup: async () => [workingAddress], ca: cert })(original),
    { code: 'ERR_TLS_CERT_ALTNAME_INVALID' });
  assert.equal(received.length, 1, 'failed certificate verification sends no HTTP request');
  mode = 'redirect';
  await assert.rejects(send(original), /peer_transport_rejected/);
  assert.equal(received.length, 2, 'the redirect did not cause a second HTTP request');
  mode = 'oversize';
  await assert.rejects(send(original), /http_body_budget/);
  assert.equal(received.length, 3);

  const timedSend = nodeTransport({ ...config, qualification_until_ms: Date.now() + 100 }, [hostname],
    { lookup: async () => [silentAddress], ca: cert });
  await assert.rejects(timedSend(original), { name: 'TimeoutError' });
  await silentSockets.at(-1).closed;
  assert.equal(received.length, 3);

  mode = 'stall';
  const deadline = Date.now() + 250;
  const timedResponse = nodeTransport({ ...config, qualification_until_ms: deadline }, [hostname], { lookup, ca: cert });
  await assert.rejects(timedResponse(original), { code: 'ECONNRESET' });
  assert.ok(Date.now() >= deadline - 5, 'the response stream reached the request deadline');
  assert.equal(received.length, 4, 'timeout after the POST did not cause a second request');
  await stalled;

  assert.throws(() => nodeTransport(config, [unrelatedHost]), /tls_race_exchange_hosts/);
  const fallbackPayload = { to: 2 };
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    assert.equal(url, config.peers[2]); assert.equal(options.body, JSON.stringify(fallbackPayload));
    return Response.json({ ok: true });
  });
  assert.deepEqual(await send(fallbackPayload), { ok: true });
});
