"use client";

import useSWR from "swr";
import Link from "next/link";
import {
  ApiError,
  PortfolioOverview,
  DecisionRow,
  getPortfolioOverview,
  getRecentDecisions,
} from "@/lib/api";
import { cn } from "@/lib/utils";
import { STEADY_MS } from "@/lib/swr";

function StatCard({
  label,
  value,
  subValue,
  color,
  unavailable,
}: {
  label: string;
  value: string;
  subValue?: string;
  color?: string;
  unavailable?: boolean;
}) {
  return (
    <div className="rounded-xl border border-[var(--border-color)] bg-[var(--bg-card)] p-5">
      <p className="text-xs font-medium uppercase tracking-wider text-[var(--text-muted)]">
        {label}
      </p>
      <p
        className={cn(
          "mono mt-2 text-2xl font-bold",
          unavailable
            ? "text-[var(--text-muted)]"
            : color || "text-[var(--text-primary)]"
        )}
      >
        {value}
      </p>
      {subValue && (
        <p className="mt-1 text-xs text-[var(--text-muted)]">{subValue}</p>
      )}
    </div>
  );
}

export default function OverviewPage() {
  const { data, error, isLoading } = useSWR<PortfolioOverview>(
    "portfolio-overview",
    getPortfolioOverview,
    { refreshInterval: STEADY_MS }
  );

  const { data: decisions } = useSWR<{ decisions: DecisionRow[] }>(
    "overview-decisions",
    () => getRecentDecisions(10),
    { refreshInterval: STEADY_MS }
  );

  if (error) {
    return (
      <div className="rounded-xl border border-[var(--accent-red)] bg-[var(--accent-red)]/5 p-6">
        <h3 className="font-bold text-[var(--accent-red)]">
          Cannot reach the backend
        </h3>
        <p className="mt-2 text-sm text-[var(--text-secondary)]">
          {error instanceof ApiError ? error.message : String(error)}
        </p>
        <p className="mt-3 text-xs text-[var(--text-muted)]">
          Start it with:{" "}
          <code className="rounded bg-[var(--bg-tertiary)] px-1 py-0.5">
            uvicorn app.main:app --reload --port 8000
          </code>
        </p>
      </div>
    );
  }

  if (isLoading && !data) {
    return (
      <div className="rounded-xl border border-[var(--border-color)] bg-[var(--bg-card)] p-12 text-center">
        <p className="text-sm text-[var(--text-muted)]">Loading overview…</p>
      </div>
    );
  }

  const d = data!;

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <h2 className="text-xl font-bold text-[var(--text-primary)]">
            Overview
          </h2>
          <p className="text-sm text-[var(--text-muted)]">
            System status and today&apos;s activity
          </p>
        </div>
        <div className="flex items-center gap-2">
          <span className="status-dot online" />
          <span className="text-sm text-[var(--text-secondary)]">
            {d.system_status}
          </span>
        </div>
      </div>

      {/* Portfolio values are unavailable without an execution wallet.
          Shown as such rather than as a fabricated $0.00 (§93). */}
      {!d.equity_available && (
        <div className="rounded-lg border border-[var(--accent-yellow)]/40 bg-[var(--accent-yellow)]/5 px-4 py-3">
          <p className="text-xs font-medium text-[var(--accent-yellow)]">
            Portfolio values unavailable
          </p>
          <p className="mt-1 text-xs text-[var(--text-muted)]">
            {d.equity_unavailable_reason}
          </p>
        </div>
      )}

      <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
        <StatCard
          label="Portfolio"
          value={d.total_equity_usd == null ? "n/a" : `$${d.total_equity_usd}`}
          subValue={d.total_equity_usd == null ? "no execution wallet" : undefined}
          unavailable={d.total_equity_usd == null}
        />
        <StatCard
          label="Today's P&L"
          value={d.daily_pnl_usd == null ? "n/a" : `$${d.daily_pnl_usd}`}
          unavailable={d.daily_pnl_usd == null}
        />
        <StatCard
          label="Open Positions"
          value={String(d.open_positions)}
        />
        <StatCard
          label="Trading Mode"
          value={d.trading_mode}
          subValue={
            d.emergency_stop
              ? "emergency stop active"
              : d.is_paused
              ? "paused"
              : undefined
          }
          color={
            d.trading_mode === "OFF"
              ? "text-[var(--text-muted)]"
              : "text-[var(--accent-blue)]"
          }
        />
      </div>

      <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
        <StatCard label="Tracked Wallets" value={String(d.tracked_wallets)} />
        <StatCard label="Active Wallets" value={String(d.active_wallets)} />
        <StatCard
          label="Today: Copied"
          value={String(d.today_copies)}
          color="text-[var(--accent-green)]"
        />
        <StatCard
          label="Today: Skipped"
          value={String(d.today_skips)}
          color="text-[var(--accent-red)]"
        />
      </div>

      {/* Live activity */}
      <div className="rounded-xl border border-[var(--border-color)] bg-[var(--bg-card)] p-6">
        <h3 className="text-sm font-semibold uppercase tracking-wider text-[var(--text-muted)]">
          Live Wallet Activity
        </h3>

        {!decisions || decisions.decisions.length === 0 ? (
          <div className="mt-4 py-8 text-center">
            <p className="text-sm text-[var(--text-muted)]">
              No wallet events yet.
            </p>
            <p className="mx-auto mt-2 max-w-md text-xs text-[var(--text-muted)]">
              Live activity requires the WebSocket listener, which needs{" "}
              <code className="rounded bg-[var(--bg-tertiary)] px-1">
                HELIUS_API_KEY
              </code>{" "}
              configured and at least one wallet set to MONITORING.
            </p>
            {d.tracked_wallets === 0 && (
              <Link
                href="/wallets"
                className="mt-4 inline-block rounded-lg bg-[var(--accent-blue)] px-4 py-2 text-sm font-medium text-white hover:opacity-90"
              >
                + Add a wallet to track
              </Link>
            )}
          </div>
        ) : (
          <div className="mt-4 space-y-2">
            {decisions.decisions.map((dec) => (
              <div
                key={dec.id}
                className="flex items-center justify-between rounded-lg border border-[var(--border-color)] px-3 py-2"
              >
                <div className="flex items-center gap-3">
                  <span className="font-mono text-xs text-[var(--text-muted)]">
                    {dec.created_at
                      ? new Date(dec.created_at).toLocaleTimeString()
                      : "—"}
                  </span>
                  <span className="font-mono text-xs">
                    {dec.wallet_address.slice(0, 6)}…
                  </span>
                  <span className="text-sm">
                    {dec.side} {dec.token_symbol ?? dec.token_address.slice(0, 8)}
                  </span>
                </div>
                <span
                  className={cn(
                    "rounded px-2 py-0.5 text-xs font-bold",
                    dec.outcome === "COPY"
                      ? "bg-[var(--accent-green)]/15 text-[var(--accent-green)]"
                      : "bg-[var(--accent-red)]/15 text-[var(--accent-red)]"
                  )}
                >
                  {dec.outcome}
                  {dec.copy_score != null && ` · ${dec.copy_score}`}
                </span>
              </div>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}
