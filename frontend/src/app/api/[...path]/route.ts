/**
 * Server-side proxy to the FastAPI backend.
 *
 * WHY THIS EXISTS
 *
 * `backend/app/api/auth.py` guards every route that can move money or
 * mint a signing key behind `Authorization: Bearer <EXECUTION_API_TOKEN>`.
 * The dashboard calls those routes. Before this file it sent no such
 * header, so in any deployment where `ENVIRONMENT` is not `development`
 * every guarded call returned 401 — including `POST /api/trading/mode`
 * and the execution-wallet flow.
 *
 * The token CANNOT live in the browser. Next inlines every
 * `NEXT_PUBLIC_*` value into the JavaScript bundle at build time, so a
 * token placed there is readable by anyone who loads the page — which
 * `auth.py`'s own docstring warns about, and `frontend/.env.example`
 * states as a rule. A shared secret that ships to every visitor is not
 * a shared secret.
 *
 * So the browser talks to THIS Next server on its own origin, and this
 * handler — running in Node, where `process.env` is private — attaches
 * the credential and forwards the call. The token never crosses the
 * network to a client.
 *
 * TWO THINGS THIS FIXES FOR FREE
 *
 * CORS stops existing. Every browser request is now same-origin, so the
 * whole class of "the backend answered but the browser refused the
 * response" failures that `lib/api.ts` works so hard to diagnose can no
 * longer occur from the dashboard.
 *
 * And `NEXT_PUBLIC_API_URL` no longer needs to be reachable FROM THE
 * BROWSER. Only this server needs to reach the backend, so the API can
 * sit on a private network with no public ingress at all.
 *
 * WHAT THIS IS NOT
 *
 * Not authentication. There are still no users and no sessions — anyone
 * who can load this page can drive the backend through it. It moves the
 * boundary from "anything that can reach the API port" to "anything
 * that can reach the dashboard", which is the boundary a single-tenant
 * deployment can actually defend with a firewall or an SSO proxy in
 * front of Next. Real per-user auth attaches at `TenantContext`, as
 * `backend/app/services/scope.py` describes.
 */

import { NextRequest, NextResponse } from "next/server";

/**
 * Never prerender or cache. These are live reads of a trading system;
 * a cached portfolio or trading mode is a wrong one.
 */
export const dynamic = "force-dynamic";
export const revalidate = 0;

/**
 * Serverless execution ceiling, in seconds.
 *
 * Set because the default is too tight for this backend once it is not
 * on localhost. Measured against the real database (Supabase, Tokyo,
 * roughly 1s per round trip):
 *
 *     /api/health                 0.02s
 *     /api/trading/positions      1.39s
 *     /api/activity/summary       2.47s
 *     /api/portfolio/overview     3.62s
 *     /api/activity?limit=25      4.86s
 *
 * Those are LOCAL figures — a hosted deployment adds the hop from the
 * serverless region to the backend on top. The slowest read is already
 * within a small factor of a 10s platform default, and a proxy that is
 * killed mid-flight surfaces to the dashboard as "cannot reach the
 * backend", which points the reader at the wrong problem entirely.
 *
 * 30s is a ceiling, not a target: a request that takes 30s is broken
 * and should be fixed at the query. It exists so a slow read fails as a
 * slow read rather than as a fabricated connectivity error.
 */
export const maxDuration = 30;

/**
 * Where the backend lives, as THIS SERVER must address it.
 *
 * Deliberately not a `NEXT_PUBLIC_*` name: this value is resolved in
 * Node at request time, never inlined into the bundle, so it may point
 * at a private address the browser could not reach.
 *
 * `NEXT_PUBLIC_API_URL` is honoured as a fallback so existing
 * deployments keep working after this change rather than breaking on
 * upgrade, but `BACKEND_ORIGIN` is the name to set.
 */
function backendOrigin(): string {
  const raw =
    process.env.BACKEND_ORIGIN ||
    process.env.NEXT_PUBLIC_API_URL ||
    "http://localhost:8000";
  return raw.replace(/\/+$/, "");
}

/**
 * Headers we refuse to forward upstream.
 *
 * `authorization` is on the list on purpose: this handler decides what
 * credential the backend sees. Passing a client-supplied one through
 * would let anyone who can reach the dashboard present an arbitrary
 * token, turning the proxy into an oracle for guessing it.
 *
 * `host` and `connection` are hop-by-hop or origin-specific and would
 * confuse the upstream server. `content-length` is dropped because we
 * re-encode the body and the original length may no longer be correct.
 */
const STRIPPED_REQUEST_HEADERS = new Set([
  "authorization",
  "host",
  "connection",
  "content-length",
  "transfer-encoding",
  "upgrade",
  "cookie",
]);

/** Response headers that describe the proxy hop, not the payload. */
const STRIPPED_RESPONSE_HEADERS = new Set([
  "content-encoding",
  "content-length",
  "transfer-encoding",
  "connection",
]);

function upstreamHeaders(req: NextRequest): Headers {
  const out = new Headers();
  req.headers.forEach((value, key) => {
    if (!STRIPPED_REQUEST_HEADERS.has(key.toLowerCase())) {
      out.set(key, value);
    }
  });

  // The whole point of the file.
  const token = (process.env.EXECUTION_API_TOKEN || "").trim();
  if (token) {
    out.set("authorization", `Bearer ${token}`);
  }

  return out;
}

async function proxy(req: NextRequest, path: string[]): Promise<Response> {
  const target =
    `${backendOrigin()}/api/${path.map(encodeURIComponent).join("/")}` +
    req.nextUrl.search;

  // GET/HEAD must not carry a body; anything else forwards the raw bytes
  // so the backend parses exactly what the client sent.
  const method = req.method.toUpperCase();
  const body =
    method === "GET" || method === "HEAD"
      ? undefined
      : await req.arrayBuffer();

  let upstream: Response;
  try {
    upstream = await fetch(target, {
      method,
      headers: upstreamHeaders(req),
      body,
      cache: "no-store",
      redirect: "manual",
    });
  } catch (err) {
    // The dashboard is up and the backend is not. Reported as 502 with
    // the same `detail` shape every backend error uses, so `lib/api.ts`
    // renders it through one path instead of needing a special case.
    return NextResponse.json(
      {
        detail:
          `The dashboard could not reach the backend at ${backendOrigin()}. ` +
          `It is not answering — check the API process is running and that ` +
          `BACKEND_ORIGIN points at it. (${
            err instanceof Error ? err.message : String(err)
          })`,
      },
      {
        status: 502,
        headers: { "x-wallet-autopilot-error": "proxy" },
      }
    );
  }

  const headers = new Headers();
  upstream.headers.forEach((value, key) => {
    if (!STRIPPED_RESPONSE_HEADERS.has(key.toLowerCase())) {
      headers.set(key, value);
    }
  });
  headers.set("cache-control", "no-store");

  // 204/304 must not carry a body, and constructing one with a body is
  // a runtime error rather than a silent no-op.
  const status = upstream.status;
  if (status === 204 || status === 304) {
    return new NextResponse(null, { status, headers });
  }

  return new NextResponse(upstream.body, { status, headers });
}

/**
 * Next 14 passes `params` as a plain object. (Next 15 made it a
 * Promise; if this project upgrades, these six signatures are the
 * single place that changes.)
 */
type Ctx = { params: { path: string[] } };

export async function GET(req: NextRequest, ctx: Ctx) {
  return proxy(req, ctx.params.path);
}
export async function POST(req: NextRequest, ctx: Ctx) {
  return proxy(req, ctx.params.path);
}
export async function PATCH(req: NextRequest, ctx: Ctx) {
  return proxy(req, ctx.params.path);
}
export async function PUT(req: NextRequest, ctx: Ctx) {
  return proxy(req, ctx.params.path);
}
export async function DELETE(req: NextRequest, ctx: Ctx) {
  return proxy(req, ctx.params.path);
}
export async function HEAD(req: NextRequest, ctx: Ctx) {
  return proxy(req, ctx.params.path);
}
