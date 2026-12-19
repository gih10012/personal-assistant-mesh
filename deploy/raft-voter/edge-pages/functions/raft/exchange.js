export function onRequestPost({ request, env }) {
  const url = new URL(request.url);
  if (url.pathname !== '/raft/exchange' || url.search) {
    return new Response(null, { status: 404 });
  }
  return env.RAFT_VOTER.fetch(request);
}
