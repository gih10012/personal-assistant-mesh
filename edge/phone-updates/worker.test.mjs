import assert from 'node:assert/strict';
import test from 'node:test';

import {createHash} from 'node:crypto';
import worker, {PhoneOrigin} from './worker.mjs';

test('serves original and additional artifacts by exact hash behind the enrolled bearer', async () => {
  const origin = 'https://phone.invalid';
  const token = 'a'.repeat(48);
  const runtime = '{"format":"runtime"}';
  const distribution = '{"format":"distribution"}';
  const sha = value => createHash('sha256').update(value).digest('hex');
  const hash = sha(distribution);
  const env = {PHONE_PUBLIC_ORIGIN: origin, PHONE_UPDATE_TOKEN_SHA256: sha(token),
    PHONE_UPDATE_MANIFEST: '{"signed":true}', PHONE_UPDATE_ARTIFACT: runtime,
    PHONE_UPDATE_ARTIFACT_SHA256: sha(runtime), PHONE_UPDATE_ADDITIONAL_ARTIFACTS: JSON.stringify({[hash]: distribution})};
  const fetch = (digest, authorized = true) => worker.fetch(new Request(origin + '/v1/harmony/updates/artifacts/' + digest,
    {headers: authorized ? {Authorization: `Bearer ${token}`} : {}}), env);
  assert.equal((await fetch(hash, false)).status, 401);
  assert.equal(await (await fetch(sha(runtime))).text(), runtime);
  assert.equal(await (await fetch(hash)).text(), distribution);
  env.PHONE_UPDATE_ADDITIONAL_ARTIFACTS = JSON.stringify({[hash]: distribution + ' '});
  assert.equal((await fetch(hash)).status, 404);
  delete env.PHONE_UPDATE_ADDITIONAL_ARTIFACTS;
  assert.equal(await (await fetch(sha(runtime))).text(), runtime);
});

test('stable phone endpoint forwards the original request once to the enrolled HTTPS authority', async (t) => {
  const origin = 'https://phone.invalid';
  const authority = 'https://owner-authority.invalid/phone/node';
  const token = 'Bearer ' + 'a'.repeat(48);
  const body = JSON.stringify({action: 'mesh_chat_send', arguments: {event_id: 'original-event-1'}});
  const request = (data = body) => new Request(origin + '/phone/node', {
    method: 'POST', body: data,
    headers: {Authorization: token, 'Content-Type': 'application/json; charset=utf-8', Cookie: 'private=1'},
  });
  const env = {PHONE_PUBLIC_ORIGIN: origin, PHONE_NODE_AUTHORITY: authority};
  let response = Response.json({event_id: 'original-event-1'});
  const upstream = t.mock.method(globalThis, 'fetch', async (url, options) => {
    assert.equal(url.href, authority);
    assert.equal(options.headers.Authorization, token);
    assert.equal(options.headers.Cookie, undefined);
    assert.equal(options.redirect, 'manual');
    assert.equal(new TextDecoder().decode(options.body), body);
    return response;
  });

  const offline = await worker.fetch(request(), {PHONE_PUBLIC_ORIGIN: origin});
  assert.equal(offline.status, 503);
  const accepted = await worker.fetch(request(), env);
  assert.equal(accepted.status, 200);
  assert.equal((await accepted.json()).event_id, 'original-event-1');
  response = new Response(null, {status: 307, headers: {location: 'https://untrusted.invalid'}});
  assert.equal((await worker.fetch(request(), env)).status, 503);
  assert.equal(upstream.mock.callCount(), 2);
  assert.equal((await worker.fetch(request('a'.repeat(128 * 1024 + 1)), env)).status, 413);
  assert.equal(upstream.mock.callCount(), 2);
});

test('ready tunnel registration preserves the newer route across a replay', async (t) => {
  const token = 'b'.repeat(48);
  const route = new Map();
  const store = {get: route.get.bind(route), put: route.set.bind(route), transaction: (fn) => fn(store)};
  const authority = new PhoneOrigin({storage: store}, {
    PHONE_ROUTE_TOKEN_SHA256: createHash('sha256').update(token).digest('hex'),
  });
  const old = 'https://original.trycloudflare.com/phone/node';
  const next = 'https://replacement.trycloudflare.com/phone/node';
  const register = (target, sequence, auth = token) => authority.fetch(new Request('https://origin.invalid/_amita/phone-origin', {
    method: 'PUT', headers: {Authorization: `Bearer ${auth}`}, body: JSON.stringify({target, sequence}),
  }));
  const probe = t.mock.method(globalThis, 'fetch', async (url) => {
    assert.match(url, /\.trycloudflare\.com\/_amita\/phone-tunnel-ready$/);
    return new Response('amita-phone-tokyo');
  });
  assert.equal((await register(next, 2, 'wrong')).status, 401);
  assert.equal(probe.mock.callCount(), 0);
  assert.equal((await register(old, 1)).status, 200);
  assert.equal((await register(next, 2)).status, 200);
  assert.equal((await register(old, 1)).status, 409);
  assert.equal((await register(next, 2)).status, 200);
  const current = await authority.fetch(new Request('https://origin.invalid/current'));
  assert.deepEqual(await current.json(), {target: next});
});
