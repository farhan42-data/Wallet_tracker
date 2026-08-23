/** @type {import('next').NextConfig} */

/*
 * The `/api/:path*` rewrite that used to live here has been REMOVED, and
 * deliberately not replaced.
 *
 * It forwarded browser calls straight to the backend. That is now the
 * job of the route handler in `src/app/api/[...path]/route.ts`, which
 * does the same forwarding AND attaches the `EXECUTION_API_TOKEN`
 * bearer credential the backend requires on every route that can move
 * money or mint a signing key.
 *
 * Keeping both would be a live hazard rather than harmless redundancy.
 * A plain `rewrites()` array is applied `afterFiles`, so the route
 * handler wins today — but anything that promoted the rewrite to
 * `beforeFiles` would silently route around the handler, strip the
 * credential, and turn every write into a 401 with no obvious cause.
 * One path to the backend, and it is the one that authenticates.
 */
const nextConfig = {
  output: "standalone",
};

module.exports = nextConfig;
