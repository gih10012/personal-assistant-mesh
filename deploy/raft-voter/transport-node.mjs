import { lookup as resolveAddresses } from 'node:dns/promises';
import { Agent, request as httpsRequest } from 'node:https';
import { isIP } from 'node:net';
import { Readable } from 'node:stream';
import { connect as tlsConnect } from 'node:tls';
import { need } from './codec.mjs';
import { transport } from './http.mjs';

function selectAddresses(answers) {
  const selected = { 4: new Set(), 6: new Set() };
  for (const { address, family } of answers) {
    if (selected[family]?.size < 2) selected[family].add(address);
    if (selected[4].size + selected[6].size === 4) break;
  }
  return [4, 6].flatMap(family => [...selected[family]].map(address => ({ address, family })));
}

function raceTLS(url, signal, lookup, ca) {
  return new Promise((resolve, reject) => {
    const pending = new Set();
    let settled = false, lastError;
    function settle(error, winner) {
      if (settled) return;
      settled = true;
      signal.removeEventListener('abort', abort);
      for (const socket of pending) if (socket !== winner) socket.destroy();
      pending.clear();
      if (error) reject(error); else resolve(winner);
    }
    function abort() { settle(signal.reason); }
    if (signal.aborted) return abort();
    signal.addEventListener('abort', abort, { once: true });
    void Promise.resolve().then(() => lookup(url.hostname, { all: true })).then(answers => {
      if (settled) return;
      const candidates = selectAddresses(answers);
      need(candidates.length, 'tls_race_no_resolved_addresses');
      for (const { address, family } of candidates) {
        const socket = tlsConnect({ host: address, family, port: Number(url.port || 443),
          servername: url.hostname, rejectUnauthorized: true, ALPNProtocols: ['http/1.1'], ca });
        pending.add(socket);
        socket.on('error', error => { lastError = error; });
        socket.once('close', () => {
          if (pending.delete(socket) && pending.size === 0) {
            settle(lastError ?? new Error('raft_voter_tls_race_closed_before_handshake'));
          }
        });
        socket.once('secureConnect', () => settle(null, socket));
      }
    }).catch(settle);
  });
}

async function requestWithRace(url, options, lookup, ca) {
  const socket = await raceTLS(url, options.signal, lookup, ca);
  const agent = new Agent({ keepAlive: false });
  // Only the authenticated winner gets the HTTP request. The agent has no
  // other connection to try if the peer stops responding after the write.
  agent.createConnection = () => socket;
  try {
    return await new Promise((resolve, reject) => {
      const request = httpsRequest(url, { agent, method: options.method, signal: options.signal,
        headers: { ...options.headers, 'content-length': Buffer.byteLength(options.body) } }, response => {
        const ok = response.statusCode >= 200 && response.statusCode < 300;
        if (!ok) response.destroy();
        const body = ok ? Readable.toWeb(response, { strategy: { highWaterMark: response.readableHighWaterMark,
          size: chunk => chunk.length } }) : null;
        resolve({ ok, body });
      });
      request.once('error', reject);
      request.once('close', () => agent.destroy());
      request.end(options.body);
    });
  } catch (error) {
    agent.destroy();
    socket.destroy();
    throw error;
  }
}

export function nodeTransport(config, raceHosts = [], { lookup = resolveAddresses, ca } = {}) {
  need(Array.isArray(raceHosts) && raceHosts.length <= 2, 'tls_race_exchange_hosts');
  if (!raceHosts.length) return transport(config);
  const exchangeHosts = new Set(Object.values(config.peers).filter(route => route !== 'accept_exchange')
    .map(route => new URL(route)).filter(url => url.protocol === 'https:' && url.pathname === '/raft/exchange')
    .map(url => url.hostname));
  const hosts = new Set(raceHosts);
  need(hosts.size === raceHosts.length && raceHosts.every(host => exchangeHosts.has(host) && !isIP(host) && !host.startsWith('[')),
    'tls_race_exchange_hosts');
  return transport(config, (route, options) => {
    const url = new URL(route);
    return hosts.has(url.hostname) && url.pathname === '/raft/exchange' ? requestWithRace(url, options, lookup, ca)
      : fetch(route, options);
  });
}
