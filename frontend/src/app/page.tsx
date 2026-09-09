"use client";

import useSWR from "swr";
import Link from "next/link";
import {
  ApiError,
  PortfolioOverview,
  DecisionsResponse,
  getPortfolioOverview,
  getRecentDecisions,
} from "@/lib/api";
import { cn } from "@/lib/utils";
import { TokenIcon } from "@/components/tokens/TokenIcon";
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

  const { data: decisions } = useSWR<DecisionsResponse>(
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

      {/* USD is unavailable. The PORTFOLIO IS NOT.
          This banner said "Portfolio values unavailable", which was
          true when the tiles below showed nothing. They now show real
          SOL figures, so the old heading contradicted the numbers next
          to it — and the reason text was always specifically about USD
          conversion, never about the portfolio. */}
      {!d.equity_available && (
        <div className="rounded-lg border border-[var(--border-color)] bg-[var(--bg-tertiary)]/40 px-4 py-3">
          <p className="text-xs font-medium text-[var(--text-secondary)]">
            Figures are in SOL, not USD
          </p>
          <p className="mt-1 text-xs text-[var(--text-muted)]">
            {d.equity_unavailable_reason}
          </p>
        </div>
      )}
      {d.pnl_notes?.length > 0 && (
        <div className="rounded-lg border border-[var(--accent-yellow)]/40 bg-[var(--accent-yellow)]/5 px-4 py-3">
          {d.pnl_notes.map((n) => (
            <p key={n} className="text-xs text-[var(--text-muted)]">
              {n}
            </p>
          ))}
        </div>
      )}

      <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
        {/* PORTFOLIO AND P&L ARE REPORTED IN SOL.
            These tiles read `total_equity_usd` and `daily_pnl_usd`,
            which the API deliberately returns as null — USD needs a
            live price oracle and SOL_USD_REFERENCE_RATE is a constant,
            so a dollar figure would be a guess dressed as a
            measurement. The tiles therefore showed "n/a" and "no
            execution wallet" while the backend was returning perfectly
            good SOL figures for the PAPER book all along.
            The SOL fields are the real ones: `invested_sol`,
            `portfolio_value_sol`, `realized_pnl_sol`. */}
        <StatCard
          label={`Invested (${d.ledger})`}
          value={
            d.invested_sol == null
              ? "n/a"
              : `${d.invested_sol.toFixed(4)} SOL`
          }
          subValue={
            d.portfolio_value_sol == null
              ? `${d.unmarked_positions ?? 0} position(s) unpriced`
              : `value ${d.portfolio_value_sol.toFixed(4)} SOL`
          }
          unavailable={d.invested_sol == null}
        />
        <StatCard
          label={`Realised P&L (${d.ledger})`}
          value={
            d.realized_pnl_sol == null
              ? "n/a"
              : `${d.realized_pnl_sol >= 0 ? "+" : ""}${d.realized_pnl_sol.toFixed(4)} SOL`
          }
          subValue={
            d.win_rate == null ? undefined : `win rate ${d.win_rate}%`
          }
          color={
            d.realized_pnl_sol == null
              ? undefined
              : d.realized_pnl_sol >= 0
                ? "text-[var(--accent-green)]"
                : "text-[var(--accent-red)]"
          }
          unavailable={d.realized_pnl_sol == null}
        />
        <StatCard
          label="Open Positions"
          value={String(d.open_positions)}
          /* Which book this counts. It used to count `user_positions`
             (the LIVE ledger) in every mode, so it read 0 while the
             Trading page listed eleven PAPER positions. */
          subValue={`${d.open_positions_ledger ?? d.ledger} ledger`}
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
        {/* MONITORING, not `is_active`. `is_active` is a soft-delete
            flag: five wallets were active while four were actually
            subscribed, so this tile overstated what the listener
            watches. This is the number that matches the listener's
            subscription count on the Live Activity page. */}
        <StatCard
          label="Monitored Wallets"
          value={String(d.monitoring_wallets ?? d.active_wallets)}
          subValue={
            d.monitoring_wallets != null &&
            d.active_wallets != null &&
            d.active_wallets !== d.monitoring_wallets
              ? `${d.active_wallets} active, ${d.monitoring_wallets} subscribed`
              : "subscribed to the listener"
          }
        />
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
            {/* A row used to be time + 6 characters of address + side.
                That could not answer "which token", "how much", "when
                on chain", or "why was this one skipped when that one
                copied" — all of which the API returns. */}
            {decisions.decisions.map((dec) => {
              const chain = dec.block_time ? new Date(dec.block_time) : null;
              const seen = dec.detected_at ? new Date(dec.detected_at) : null;
              // Flagged when we processed it long after it happened —
              // e.g. an observation that waited through a restart. The
              // row would otherwise look like a trade that occurred at
              // a time the user knows nothing happened.
              const lateBy =
                chain && seen ? seen.getTime() - chain.getTime() : 0;
              const detectedLate = lateBy > 5 * 60 * 1000;
              return (
                <div
                  key={dec.id}
                  className="rounded-lg border border-[var(--border-color)] px-3 py-2.5"
                >
                  <div className="flex items-start justify-between gap-3">
                    <div className="min-w-0 flex-1">
                      {/* Line 1 — what happened, on chain */}
                      <div className="flex flex-wrap items-center gap-2">
                        <span
                          className={cn(
                            "rounded px-1.5 py-0.5 text-[11px] font-bold",
                            dec.side === "BUY"
                              ? "bg-[var(--accent-green)]/15 text-[var(--accent-green)]"
                              : "bg-[var(--accent-red)]/15 text-[var(--accent-red)]"
                          )}
                        >
                          {dec.side}
                        </span>
                        <span className="inline-flex items-center gap-1.5 text-sm font-medium">
                          <TokenIcon
                            src={dec.token_icon}
                            symbol={dec.token_symbol}
                          />
                          {dec.token_symbol ?? "unknown symbol"}
                        </span>
                        <button
                          type="button"
                          onClick={() =>
                            navigator.clipboard?.writeText(dec.token_address)
                          }
                          title={`${dec.token_address} — click to copy`}
                          className="font-mono text-[11px] text-[var(--text-muted)] hover:text-[var(--accent-blue)]"
                        >
                          {dec.token_address.slice(0, 8)}…
                          {dec.token_address.slice(-6)} ⧉
                        </button>
                      </div>

                      {/* Line 2 — who, and when it really happened */}
                      <div className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-[var(--text-muted)]">
                        <Link
                          href="/wallets"
                          title={dec.wallet_address}
                          className="font-mono hover:text-[var(--accent-blue)]"
                        >
                          {dec.wallet_address.slice(0, 6)}…
                          {dec.wallet_address.slice(-4)}
                        </Link>
                        <span title="Time the transaction landed on Solana">
                          chain:{" "}
                          {chain
                            ? `${chain.toLocaleDateString()} ${chain.toLocaleTimeString()}`
                            : "—"}
                        </span>
                        {detectedLate && seen && (
                          <span
                            className="text-[var(--accent-yellow)]"
                            title="We observed this well after it happened on chain — usually an observation processed after a restart."
                          >
                            seen {seen.toLocaleDateString()}{" "}
                            {seen.toLocaleTimeString()}
                          </span>
                        )}
                      </div>

                      {/* Line 3 — the money */}
                      <div className="mt-1 flex flex-wrap gap-x-3 text-[11px] text-[var(--text-secondary)]">
                        {dec.source_entry_price_sol != null && (
                          <span>
                            entry {dec.source_entry_price_sol.toFixed(9)} SOL
                          </span>
                        )}
                        {dec.source_quantity != null && (
                          <span>qty {dec.source_quantity.toLocaleString()}</span>
                        )}
                        {dec.approved_notional_sol != null && (
                          <span>
                            we staked {dec.approved_notional_sol.toFixed(4)} SOL
                          </span>
                        )}
                        {dec.market_cap_usd != null && (
                          <span>
                            mcap ${dec.market_cap_usd.toLocaleString()}
                          </span>
                        )}
                        {dec.liquidity_usd != null && (
                          <span>liq ${dec.liquidity_usd.toLocaleString()}</span>
                        )}
                      </div>
                    </div>

                    <span
                      className={cn(
                        "shrink-0 rounded px-2 py-0.5 text-xs font-bold",
                        dec.outcome === "COPY"
                          ? "bg-[var(--accent-green)]/15 text-[var(--accent-green)]"
                          : "bg-[var(--accent-red)]/15 text-[var(--accent-red)]"
                      )}
                      title={`Copy score. COPY requires ${decisions.min_copy_score}.`}
                    >
                      {dec.outcome}
                      {dec.copy_score != null && ` · ${dec.copy_score}`}
                    </span>
                  </div>

                  {/* Line 4 — WHY. The answer to "same score, different
                      outcome": a passing score can still be vetoed. */}
                  {dec.deciding_reason && (
                    <p className="mt-1.5 border-t border-[var(--border-color)]/50 pt-1.5 text-[11px] text-[var(--text-muted)]">
                      {dec.deciding_reason}
                    </p>
                  )}
                </div>
              );
            })}
          </div>
        )}
      </div>
    </div>
  );
}
