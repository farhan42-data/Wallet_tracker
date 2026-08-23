"use client";

import { useState } from "react";
import useSWR from "swr";
import {
  API_BASE,
  ActivityEvent,
  ActivityResponse,
  ActivitySummary,
  ApiError,
  DetailedHealth,
  getActivity,
  getActivitySummary,
  getDetailedHealth,
} from "@/lib/api";
import { cn } from "@/lib/utils";
import { CopyPerformancePanel } from "@/components/execution/CopyPerformancePanel";
import { SourceVsMine } from "@/components/execution/SourceVsMine";
import { LIVE_MS, STEADY_MS } from "@/lib/swr";

// §35. The single live cadence, shared with every other page.
const REFRESH_MS = LIVE_MS;

const STATUS_STYLE: Record<string, string> = {
  // A real fill and a simulated one must never look the same.
  LIVE_FILLED: "bg-[var(--accent-red)]/20 text-[var(--accent-red)] font-bold",
  LIVE_EXIT_FILLED: "bg-[var(--accent-purple)]/20 text-[var(--accent-purple)] font-bold",
  PAPER_FILLED: "bg-[var(--accent-green)]/15 text-[var(--accent-green)]",
  MIRROR_EXIT_FILLED: "bg-[var(--accent-blue)]/15 text-[var(--accent-blue)]",
  NO_POSITION_HELD: "bg-[var(--text-muted)]/15 text-[var(--text-muted)]",
  RISK_REJECTED: "bg-[var(--accent-red)]/15 text-[var(--accent-red)]",
  SKIPPED: "bg-[var(--text-muted)]/15 text-[var(--text-muted)]",
  WATCHING: "bg-[var(--accent-yellow)]/15 text-[var(--accent-yellow)]",
  COPY_NOT_FILLED: "bg-[var(--accent-yellow)]/15 text-[var(--accent-yellow)]",
  AWAITING_DECISION: "bg-[var(--accent-blue)]/15 text-[var(--accent-blue)]",
};

function fmt(v: number | null | undefined, d = 2, suffix = ""): string {
  if (v === null || v === undefined || Number.isNaN(v)) return "—";
  return `${v.toFixed(d)}${suffix}`;
}

function latency(ms: number | null): string {
  if (ms === null || ms === undefined) return "—";
  if (ms < 1000) return `${ms.toFixed(0)}ms`;
  if (ms < 60_000) return `${(ms / 1000).toFixed(1)}s`;
  return `${(ms / 60_000).toFixed(0)}m`;
}

export default function LiveActivityPage() {
  const [sideFilter, setSideFilter] = useState<string>("");
  const [decisionFilter, setDecisionFilter] = useState<string>("");
  const [expanded, setExpanded] = useState<string | null>(null);

  const { data, error, isLoading, isValidating } = useSWR<ActivityResponse>(
    ["activity", sideFilter, decisionFilter],
    () => getActivity(100, { side: sideFilter, decision: decisionFilter }),
    {
      refreshInterval: REFRESH_MS,

      // The request takes ~2.2s against Supabase Tokyo while this polls
      // every 2s. SWR restarts the refresh timer only after a request
      // settles, so polls do not stack — but a filter change or a focus
      // revalidation can still fire while one is in flight. Deduping
      // over a window wider than the measured p95 (~3.1s) collapses
      // those into the single request already running, so there is only
      // ever one activity fetch in flight per data stream.
      dedupingInterval: 4000,

      // Without this, changing a filter changes the SWR key, `data`
      // becomes undefined, and the whole feed is replaced by
      // "Loading activity…" for the ~2s the request takes. The previous
      // page stays on screen instead, marked stale by `isValidating`.
      keepPreviousData: true,

      // A slow refresh must never blank valid data. SWR keeps the last
      // successful value on error by default; the render path below is
      // what has to honour it.
      revalidateOnFocus: false,
    }
  );

  const { data: summary } = useSWR<ActivitySummary>(
    "activity-summary",
    getActivitySummary,
    { refreshInterval: REFRESH_MS * 3 }
  );

  const { data: health } = useSWR<DetailedHealth>(
    "activity-health",
    getDetailedHealth,
    { refreshInterval: STEADY_MS }
  );

  const listener = health?.components?.websocket_listener as
    | (Record<string, unknown> & { status?: string; subscribed_wallet_count?: number; last_event_at?: string | null })
    | undefined;

  // §62: an API error is not the same as an empty feed. Say which it is.
  //
  // Only take over the page when there is nothing to show. This used to
  // `return <ActivityErrorPanel/>` on ANY error, so a single failed
  // background refresh threw away a feed that was already on screen and
  // still perfectly valid — the user lost their data because one poll
  // out of many timed out. When data exists the error becomes a banner
  // above it instead: still honest, still visible, non-destructive.
  if (error && !data) {
    return <ActivityErrorPanel error={error} />;
  }

  const events = data?.events ?? [];

  return (
    <div className="space-y-6">
      <div className="flex items-start justify-between">
        <div>
          <h2 className="text-xl font-bold text-[var(--text-primary)]">
            Live Activity
          </h2>
          <p className="text-sm text-[var(--text-muted)]">
            Real pipeline trace · refreshing every {REFRESH_MS / 1000}s
            {/* Says a refresh is in progress WITHOUT hiding the data
                that is already rendered below. The old code could only
                express "loading" by replacing the whole feed. */}
            {isValidating && data ? (
              <span className="ml-2 text-[var(--accent-blue)]">· updating…</span>
            ) : null}
          </p>
        </div>
        {listener && (
          <div className="text-right">
            <p className="text-xs text-[var(--text-muted)]">Listener</p>
            <p className={cn(
              "text-sm font-semibold",
              listener.status === "CONNECTED"
                ? "text-[var(--accent-green)]"
                : "text-[var(--accent-yellow)]"
            )}>
              {String(listener.status)}
            </p>
            <p className="text-xs text-[var(--text-muted)]">
              {String(listener.subscribed_wallet_count ?? 0)} subscribed ·{" "}
              {listener.last_event_at
                ? `last event ${new Date(String(listener.last_event_at)).toLocaleTimeString()}`
                : "no events yet"}
            </p>
          </div>
        )}
      </div>

      {/* A refresh failed, but the data below is real and still valid.
          Never silently swallowed, never allowed to blank the feed. */}
      {error && data && (
        <div className="rounded-lg border border-[var(--accent-yellow)]/40 bg-[var(--accent-yellow)]/5 px-4 py-3">
          <p className="text-xs font-medium text-[var(--accent-yellow)]">
            Showing the last successful load — the most recent refresh failed
          </p>
          <p className="mt-1 text-xs text-[var(--text-muted)]">
            {error instanceof ApiError ? error.message : String(error)}
          </p>
        </div>
      )}

      {/* Stage counters */}
      {summary && (
        <div className="grid grid-cols-2 gap-3 sm:grid-cols-5">
          {[
            ["Signals", summary.signals_total],
            ["Today", summary.signals_today],
            ["Decisions", summary.decisions_total],
            ["Paper orders", summary.paper_orders_total],
            ["Open positions", summary.open_positions],
          ].map(([label, value]) => (
            <div key={String(label)}
              className="rounded-lg border border-[var(--border-color)] bg-[var(--bg-card)] px-3 py-2">
              <p className="text-[10px] uppercase tracking-wider text-[var(--text-muted)]">
                {label}
              </p>
              <p className="mono mt-1 text-lg font-bold text-[var(--text-primary)]">
                {String(value)}
              </p>
            </div>
          ))}
        </div>
      )}

      {/* Filters */}
      <div className="flex flex-wrap gap-2">
        {["", "BUY", "SELL"].map((s) => (
          <button key={s || "all-sides"} onClick={() => setSideFilter(s)}
            className={cn("rounded-lg px-3 py-1.5 text-xs font-medium",
              sideFilter === s
                ? "bg-[var(--accent-blue)]/15 text-[var(--accent-blue)]"
                : "border border-[var(--border-color)] text-[var(--text-muted)]")}>
            {s || "All sides"}
          </button>
        ))}
        <span className="mx-1 w-px bg-[var(--border-color)]" />
        {["", "COPY", "WATCH", "SKIP"].map((d) => (
          <button key={d || "all-decisions"} onClick={() => setDecisionFilter(d)}
            className={cn("rounded-lg px-3 py-1.5 text-xs font-medium",
              decisionFilter === d
                ? "bg-[var(--accent-purple)]/15 text-[var(--accent-purple)]"
                : "border border-[var(--border-color)] text-[var(--text-muted)]")}>
            {d || "All decisions"}
          </button>
        ))}
      </div>

      {/* My copy-trading performance — paper and live, side by side,
          never summed. Above the feed because "how am I doing?" is the
          question a user opens this page with. */}
      <CopyPerformancePanel />

      {/* Feed */}
      <div className="rounded-xl border border-[var(--border-color)] bg-[var(--bg-card)]">
        {isLoading && !data ? (
          <p className="p-8 text-center text-sm text-[var(--text-muted)]">
            Loading activity…
          </p>
        ) : events.length === 0 ? (
          <div className="p-8 text-center">
            <p className="text-sm text-[var(--text-muted)]">
              {data?.status === "NO_DATA"
                ? data.message
                : "No events match the current filters."}
            </p>
            {data?.status === "NO_DATA" && (
              <p className="mx-auto mt-2 max-w-lg text-xs text-[var(--text-muted)]">
                The listener is {String(listener?.status ?? "unknown")} with{" "}
                {String(listener?.subscribed_wallet_count ?? 0)} wallet(s)
                subscribed. A quiet wallet is not a broken listener.
              </p>
            )}
          </div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-xs">
              <thead>
                <tr className="border-b border-[var(--border-color)] text-left uppercase tracking-wider text-[var(--text-muted)]">
                  <th className="px-3 py-2">Time</th>
                  <th className="px-3 py-2">Wallet</th>
                  <th className="px-3 py-2">Side</th>
                  <th className="px-3 py-2">Token</th>
                  <th className="px-3 py-2 text-right">Score</th>
                  <th className="px-3 py-2">Decision / Action</th>
                  <th className="px-3 py-2">Risk / Exit</th>
                  <th className="px-3 py-2">Paper / P&L</th>
                  <th className="px-3 py-2 text-right">Latency</th>
                  <th className="px-3 py-2">Status</th>
                </tr>
              </thead>
              <tbody>
                {events.map((e) => (
                  <ActivityRow
                    key={e.event_id}
                    event={e}
                    expanded={expanded === e.event_id}
                    onToggle={() =>
                      setExpanded(expanded === e.event_id ? null : e.event_id)
                    }
                  />
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </div>
  );
}

function ActivityRow({
  event: e,
  expanded,
  onToggle,
}: {
  event: ActivityEvent;
  expanded: boolean;
  onToggle: () => void;
}) {
  return (
    <>
      <tr
        onClick={onToggle}
        className="cursor-pointer border-b border-[var(--border-color)]/50 hover:bg-[var(--bg-tertiary)]/40"
      >
        <td className="px-3 py-2 mono">
          {e.timestamp ? new Date(e.timestamp).toLocaleTimeString() : "—"}
        </td>
        <td className="px-3 py-2 mono">{e.wallet.slice(0, 8)}…</td>
        <td className={cn("px-3 py-2 font-semibold",
          e.side === "BUY" ? "text-[var(--accent-green)]" : "text-[var(--accent-red)]")}>
          {e.side}
        </td>
        <td className="px-3 py-2 mono">
          {(e.token_symbol ?? e.token).slice(0, 10)}…
        </td>
        <td className="px-3 py-2 text-right mono">
          {fmt(e.copy_score, 0)}
        </td>
        <td className="px-3 py-2 font-medium">
          {e.source_event === "SOURCE_SELL" ? (
            <span className={cn(
              "font-semibold",
              e.action === "MIRROR_EXIT"
                ? "text-[var(--accent-blue)]"
                : "text-[var(--text-muted)]"
            )}>
              {e.action_label}
            </span>
          ) : (
            e.decision ?? "—"
          )}
        </td>
        <td className={cn("px-3 py-2",
          e.risk_verdict === "APPROVE" ? "text-[var(--accent-green)]"
            : e.risk_verdict === "REJECT" ? "text-[var(--accent-red)]"
            : "text-[var(--text-muted)]")}>
          {e.source_event === "SOURCE_SELL"
            ? (e.exit_reason ?? "—")
            : (e.risk_verdict ?? "—")}
        </td>
        <td className="px-3 py-2 mono">
          {e.source_event === "SOURCE_SELL" && e.position?.realized_pnl_sol != null ? (
            <span className={
              e.position.realized_pnl_sol >= 0
                ? "text-[var(--accent-green)]"
                : "text-[var(--accent-red)]"
            }>
              {e.position.realized_pnl_sol >= 0 ? "+" : ""}
              {fmt(e.position.realized_pnl_sol, 5)} SOL
            </span>
          ) : e.paper_execution ? (
            `${fmt(e.paper_execution.notional_sol, 4)} SOL`
          ) : (
            "—"
          )}
        </td>
        <td className="px-3 py-2 text-right mono">
          {latency(e.detection_latency_ms)}
        </td>
        <td className="px-3 py-2">
          <span className={cn("rounded px-2 py-0.5 text-[10px] font-bold",
            STATUS_STYLE[e.status] ?? "bg-[var(--text-muted)]/15 text-[var(--text-muted)]")}>
            {e.status}
          </span>
        </td>
      </tr>

      {expanded && (
        <tr className="border-b border-[var(--border-color)]/50 bg-[var(--bg-tertiary)]/30">
          <td colSpan={10} className="px-4 py-3">
            {/* SOURCE vs MINE, first and prominent.
                The detail grid below it is the engineering trace; this
                is the product question — they bought this, what did I
                do about it, and why. */}
            <SourceVsMine event={e} />

            <div className="mt-4 grid gap-4 lg:grid-cols-3">
              <div>
                <p className="text-[10px] font-bold uppercase text-[var(--text-muted)]">
                  Event
                </p>
                <dl className="mt-1 space-y-0.5">
                  <Row k="signature" v={`${e.signature.slice(0, 24)}…`} />
                  <Row k="source price" v={e.source_price_sol?.toExponential(4) ?? "—"} />
                  <Row k="entry deviation" v={fmt(e.entry_deviation_pct, 3, "%")} />
                  <Row k="value" v={fmt(e.value_sol, 6, " SOL")} />
                  <Row k="dex" v={e.dex ?? "—"} />
                </dl>
              </div>

              <div>
                <p className="text-[10px] font-bold uppercase text-[var(--text-muted)]">
                  {e.source_event === "SOURCE_SELL" ? "Mirror Exit" : "Decision"}
                </p>
                {e.source_event === "SOURCE_SELL" && (
                  <p className="mb-1 text-[11px] text-[var(--accent-blue)]">
                    Source sold — this closes inventory we already held.
                    Spot only: no short position is ever opened.
                  </p>
                )}
                <dl className="mt-1 space-y-0.5">
                  <Row k="wallet score" v={fmt(e.wallet_score, 1)} />
                  <Row k="copy score" v={fmt(e.copy_score, 1)} />
                  <Row k="confidence" v={fmt(e.confidence, 1)} />
                  <Row k="intent" v={e.trade_intent?.state ?? "—"} />
                </dl>
                {e.decision_reasons?.length ? (
                  <ul className="mt-2 space-y-0.5">
                    {e.decision_reasons.slice(0, 5).map((r, i) => (
                      <li key={i} className="text-[11px] text-[var(--text-muted)]">• {r}</li>
                    ))}
                  </ul>
                ) : null}
              </div>

              <div>
                <p className="text-[10px] font-bold uppercase text-[var(--text-muted)]">
                  Execution
                </p>
                {e.paper_execution ? (
                  <dl className="mt-1 space-y-0.5">
                    <Row k="observed" v={e.paper_execution.observed_price_sol?.toExponential(4) ?? "—"} />
                    <Row k="fill" v={e.paper_execution.fill_price_sol?.toExponential(4) ?? "—"} />
                    <Row k="quantity" v={fmt(e.paper_execution.quantity, 4)} />
                    <Row k="fees" v={fmt(e.paper_execution.fees_sol, 6, " SOL")} />
                    <Row k="price quality" v={e.paper_execution.price_quality ?? "—"} />
                  </dl>
                ) : (
                  <p className="mt-1 text-[11px] text-[var(--text-muted)]">
                    No paper execution for this event.
                  </p>
                )}

                {e.position && (
                  <dl className="mt-2 space-y-0.5 border-t border-[var(--border-color)] pt-2">
                    <Row k="position" v={e.position.is_open ? "OPEN" : "CLOSED"} />
                    <Row k="realized P&L"
                      v={e.position.realized_pnl_sol !== null
                        ? `${e.position.realized_pnl_sol > 0 ? "+" : ""}${fmt(e.position.realized_pnl_sol, 6)} SOL`
                        : "—"} />
                    <Row k="unrealized"
                      v={e.position.unrealized_pnl_sol !== null
                        ? fmt(e.position.unrealized_pnl_sol, 6, " SOL")
                        : e.position.mark_quality} />
                    <Row k="exit reason" v={e.position.exit_reason ?? "—"} />
                  </dl>
                )}

                {e.risk_reasons?.length ? (
                  <ul className="mt-2 space-y-0.5">
                    {e.risk_reasons.slice(0, 3).map((r, i) => (
                      <li key={i} className="text-[11px] text-[var(--accent-red)]">⚠ {r}</li>
                    ))}
                  </ul>
                ) : null}
              </div>
            </div>
          </td>
        </tr>
      )}
    </>
  );
}

function Row({ k, v }: { k: string; v: string }) {
  return (
    <div className="flex justify-between gap-3">
      <dt className="text-[11px] text-[var(--text-muted)]">{k}</dt>
      <dd className="mono text-[11px] text-[var(--text-secondary)]">{v}</dd>
    </div>
  );
}

/**
 * Says what actually went wrong.
 *
 * The previous panel had one message for every failure — "Cannot reach
 * the backend at http://localhost:8000. Is it running?" — which was
 * printed whenever `fetch` rejected. A backend that was running and
 * returning HTTP 500 produced exactly that text, because a 500 raised
 * outside the CORS layer carries no Access-Control-Allow-Origin header
 * and the browser rejects it with the same TypeError as an unreachable
 * host. Users were told to restart a process that was already up.
 */
function ActivityErrorPanel({ error }: { error: unknown }) {
  const api = error instanceof ApiError ? error : null;
  const kind = api?.kind ?? "HTTP";

  const TITLE: Record<string, string> = {
    NETWORK: "Backend not reachable",
    BLOCKED: "Backend reachable, but the browser blocked the response",
    HTTP: `Backend error — HTTP ${api?.status ?? "?"}`,
    PARSE: "Backend returned an unreadable response",
  };

  const NEXT_STEP: Record<string, string> = {
    NETWORK:
      "Nothing is listening at that address. Start the backend, or point " +
      "NEXT_PUBLIC_API_URL at wherever it is actually running.",
    BLOCKED:
      "This is a CORS configuration problem, not an outage. The backend " +
      "is answering but does not allow this page's origin.",
    HTTP:
      "The backend was reached and answered. This is a server-side fault " +
      "— check the backend logs and /api/health/detailed. Restarting the " +
      "frontend will not help.",
    PARSE:
      "The backend answered but the body was not JSON. Something between " +
      "the browser and FastAPI may be rewriting the response.",
  };

  return (
    <div className="rounded-xl border border-[var(--accent-red)] bg-[var(--accent-red)]/5 p-6">
      <h3 className="font-bold text-[var(--accent-red)]">
        {TITLE[kind] ?? "Live Activity unavailable"}
      </h3>

      <p className="mt-2 text-sm text-[var(--text-secondary)]">
        {api ? api.message : String(error)}
      </p>

      <p className="mt-3 text-xs text-[var(--text-muted)]">
        {NEXT_STEP[kind]}
      </p>

      {/* State the two facts plainly rather than leaving them implied. */}
      <div className="mt-4 flex flex-wrap gap-2 text-[11px]">
        <span className="rounded bg-[var(--bg-tertiary)] px-2 py-1 font-mono text-[var(--text-muted)]">
          backend reached: {api ? String(api.backendReached) : "unknown"}
        </span>
        <span className="rounded bg-[var(--bg-tertiary)] px-2 py-1 font-mono text-[var(--text-muted)]">
          failure: {kind}
        </span>
        {api?.status ? (
          <span className="rounded bg-[var(--bg-tertiary)] px-2 py-1 font-mono text-[var(--text-muted)]">
            status: {api.status}
          </span>
        ) : null}
        <span className="rounded bg-[var(--bg-tertiary)] px-2 py-1 font-mono text-[var(--text-muted)]">
          api: {API_BASE === "" ? "/api (server-side proxy)" : API_BASE}
        </span>
      </div>

      <p className="mt-3 text-xs text-[var(--text-muted)]">
        This is a real failure, not an empty feed. No data is being hidden
        or substituted.
      </p>
    </div>
  );
}
