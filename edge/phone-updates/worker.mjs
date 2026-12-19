import {boundedBody} from '../relay/protocol.mjs';

const manifestPath = '/v1/harmony/updates/manifest';
const artifactPrefix = '/v1/harmony/updates/artifacts/';
const artifactPath = /^\/v1\/harmony\/updates\/artifacts\/[a-f0-9]{64}$/;
const digestPattern = /^[a-f0-9]{64}$/;
const additionalArtifactBytes = 4096;
const nodePath = '/phone/node';
const originPath = '/_amita/phone-origin';
const tunnelReady = '/_amita/phone-tunnel-ready';

function reply(status, body, type = 'text/plain; charset=utf-8') {
  return new Response(body, {
    status,
    headers: {'Content-Type': type, 'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff'},
  });
}

async function authorized(request, expected) {
  const header = request.headers.get('Authorization') ?? '';
  const token = /^Bearer ([A-Za-z0-9_-]{32,128})$/.exec(header)?.[1];
  if (!token || !digestPattern.test(expected ?? '')) return false;
  const bytes = new TextEncoder().encode(token);
  const actual = new Uint8Array(await crypto.subtle.digest('SHA-256', bytes));
  let difference = 0;
  for (let index = 0; index < actual.length; index++) {
    difference |= actual[index] ^ Number.parseInt(expected.slice(2 * index, 2 * index + 2), 16);
  }
  return difference === 0;
}

async function additionalArtifact(raw, hash) {
  if (typeof raw !== 'string' || raw.length > additionalArtifactBytes) return null;
  let artifacts;
  try { artifacts = JSON.parse(raw); } catch { return null; }
  if (!artifacts || typeof artifacts !== 'object' || Array.isArray(artifacts) ||
      !Object.hasOwn(artifacts, hash) || typeof artifacts[hash] !== 'string') return null;
  const value = new TextEncoder().encode(artifacts[hash]);
  if (value.byteLength === 0 || value.byteLength > additionalArtifactBytes) return null;
  const digest = new Uint8Array(await crypto.subtle.digest('SHA-256', value));
  const actual = Array.from(digest, byte => byte.toString(16).padStart(2, '0')).join('');
  return actual === hash ? value : null;
}

function routeOwner(env) {
  return env.PHONE_ROUTE?.get(env.PHONE_ROUTE.idFromName('tokyo'));
}

async function forwardNode(request, env) {
  let authority;
  try {
    const route = routeOwner(env);
    authority = route ? (await (await route.fetch('https://origin.invalid/current')).json()).target : null;
    authority ??= env.PHONE_NODE_AUTHORITY;
  } catch {
    return reply(503, 'phone_authority_offline');
  }
  if (!authority) return reply(503, 'phone_authority_offline');
  const target = URL.parse(authority);
  if (!target || target.protocol !== 'https:' || target.origin === env.PHONE_PUBLIC_ORIGIN
    || target.href !== target.origin + nodePath || target.username || target.password) {
    return reply(503, 'phone_authority_offline');
  }
  const bearer = request.headers.get('Authorization');
  if (!bearer || !/^Bearer [A-Za-z0-9_-]{32,128}$/.test(bearer)) return reply(401, 'phone_node_auth_required');
  const type = request.headers.get('Content-Type')?.split(';', 1)[0].trim().toLowerCase();
  if (type !== 'application/json' || request.headers.has('Content-Encoding')) {
    return reply(415, 'phone_node_json_required');
  }
  let body;
  try {
    body = await boundedBody(request, 128 * 1024);
  } catch {
    return reply(413, 'phone_node_body_limit');
  }
  if (body.length === 0) return reply(400, 'phone_node_json_required');
  try {
    const response = await fetch(target, {
      method: 'POST', body, redirect: 'manual', signal: AbortSignal.timeout(15_000),
      headers: {Authorization: bearer, 'Content-Type': 'application/json', Accept: 'application/json'},
    });
    if (response.status >= 300 && response.status < 400) {
      await response.body?.cancel().catch(() => {});
      return reply(503, 'phone_authority_unconfirmed');
    }
    return reply(response.status, await boundedBody(response, 1024 * 1024), 'application/json');
  } catch {
    return reply(503, 'phone_authority_unconfirmed');
  }
}

export class PhoneOrigin {
  constructor(ctx, env) {
    this.ctx = ctx;
    this.env = env;
  }

  async fetch(request) {
    if (request.method === 'GET' && new URL(request.url).pathname === '/current') {
      const registered = await this.ctx.storage.get('registered');
      return Response.json({target: registered?.target ?? null});
    }
    if (request.method !== 'PUT' || new URL(request.url).pathname !== originPath) {
      return reply(404, 'phone_origin_route_unavailable');
    }
    if (!await authorized(request, this.env.PHONE_ROUTE_TOKEN_SHA256)) {
      return reply(401, 'phone_origin_auth_required');
    }
    let update;
    try {
      update = JSON.parse(new TextDecoder().decode(await boundedBody(request, 1024)));
    } catch {
      return reply(400, 'phone_origin_payload_invalid');
    }
    if (!update || typeof update !== 'object' || Object.keys(update).sort().join(',') !== 'sequence,target'
      || !Number.isSafeInteger(update.sequence) || update.sequence < 1
      || typeof update.target !== 'string'
      || !/^https:\/\/[a-z0-9-]{1,63}\.trycloudflare\.com\/phone\/node$/.test(update.target)) {
      return reply(400, 'phone_origin_payload_invalid');
    }
    try {
      const target = new URL(update.target);
      const proof = await fetch(target.origin + tunnelReady, {redirect: 'manual', signal: AbortSignal.timeout(7000)});
      if (proof.status !== 200 || new TextDecoder().decode(await boundedBody(proof, 64)) !== 'amita-phone-tokyo') {
        return reply(503, 'phone_origin_probe_unavailable');
      }
    } catch {
      return reply(503, 'phone_origin_probe_unavailable');
    }
    const accepted = await this.ctx.storage.transaction(async (tx) => {
      const old = await tx.get('registered');
      if (old && update.sequence <= old.sequence) {
        return update.sequence === old.sequence && update.target === old.target;
      }
      await tx.put('registered', update);
      return true;
    });
    return accepted ? Response.json({ok: true, sequence: update.sequence}) : reply(409, 'phone_origin_stale_sequence');
  }
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (url.origin !== env.PHONE_PUBLIC_ORIGIN || url.search || url.hash) {
      return reply(404, 'phone_update_route_unavailable');
    }
    if (url.pathname === originPath && request.method === 'PUT' && env.PHONE_ROUTE) {
      return routeOwner(env).fetch(request);
    }
    if (url.pathname === nodePath && request.method === 'POST') return forwardNode(request, env);
    if (request.method !== 'GET' || (url.pathname !== manifestPath && !artifactPath.test(url.pathname))) {
      return reply(404, 'phone_update_route_unavailable');
    }
    if (!await authorized(request, env.PHONE_UPDATE_TOKEN_SHA256)) return reply(401, 'phone_update_auth_required');
    if (!env.PHONE_UPDATE_MANIFEST || !env.PHONE_UPDATE_ARTIFACT || !digestPattern.test(env.PHONE_UPDATE_ARTIFACT_SHA256 ?? '')) {
      return reply(503, 'phone_update_release_unavailable');
    }
    if (url.pathname === manifestPath) {
      return reply(200, env.PHONE_UPDATE_MANIFEST, 'application/json');
    }
    const hash = url.pathname.slice(artifactPrefix.length);
    if (hash === env.PHONE_UPDATE_ARTIFACT_SHA256) {
      return reply(200, env.PHONE_UPDATE_ARTIFACT, 'application/octet-stream');
    }
    const additional = await additionalArtifact(env.PHONE_UPDATE_ADDITIONAL_ARTIFACTS, hash);
    return additional === null ? reply(404, 'phone_update_artifact_unavailable') :
      reply(200, additional, 'application/octet-stream');
  },
};
