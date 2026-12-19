export function onRequestPost({ request, env }) {
  const url = new URL(request.url);
  if (url.pathname !== '/raft/manage' || url.search) {
    return new Response(null, { status: 404 });
  }
  const authorization = request.headers.get('authorization') ?? '';
  if (!/^Bearer [a-f0-9]{64}$/.test(authorization)) {
    return new Response(null, { status: 403 });
  }
  return env.RAFT_VOTER.fetch(request);
}
