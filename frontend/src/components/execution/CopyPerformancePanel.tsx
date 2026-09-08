"use client";

/**
 * Copy-trading performance.
 *
 * TWO LEDGERS, SIDE BY SIDE, NEVER ADDED
 *
 * The backend returns paper and live P&L as a pair with no total, and
 * this panel renders them as a pair. A simulated fill paid no slippage,
 * no priority fee, and could not have failed; adding it to real money
 * produces a number true of no portfolio that exists.
 *
 * NULL IS NOT ZERO, AND THE UI HAS TO SHOW THAT
 *
 * `unrealized_pnl_sol: null` means open positions exist that could not
 * be priced — not that they are worthless. Rendering that as "0.00" is
 * the single easiest way for this screen to lie, and it would understate
 * a portfolio exactly when its tokens are illiquid. So null renders as
 * "—" with the reason underneath, and `unmarked_positions` is shown
 * whenever it is non-zero.
 */

import useSWR from "swr";
import { STEADY_MS } from "@/lib/swr";
import { ApiError, CopyTradingPnL, LedgerPnL, fetcher } from "@/lib/api";

function sol(v: number | null | undefined, dp = 4): string {
  if (v === null || v === undefined || Number.isNaN(v)) return "—";
  const sign = v > 0 ? "+" : "";
  return `${sign}${v.toFixed(dp)}`;
}

function plainSol(v: number | null | undefined, dp = 4): string {
  if (v === null || v === undefined || Number.isNaN(v)) return "—";
  return v.toFixed(dp);
}

function pnlColor(v: number | null | undefined): string {
  if (v === null || v === undefined) return "var(--text-muted)";
  if (v > 0) return "var(--accent-green)";
  if (v < 0) return "var(--accent-red)";
  return "var(--text-secondary)";
}

function Stat({
  label,
  value,
  color,
  hint,
}: {
  label: string;
  value: string;
  color?: string;
  hint?: string;
}) {
  return (
    <div className="rounded-lg border border-[var(--border-color)] bg-[var(--bg-tertiary)] px-3 py-2">
      <p className="text-[10px] uppercase tracking-wider text-[var(--text-muted)]">
        {label}
      </p>
      <p
        className="mt-1 font-mono text-sm font-semibold"
        style={{ color: color ?? "var(--text-primary)" }}
      >
        {value}
      </p>
      {hint && (
        <p className="mt-0.5 text-[10px] text-[var(--text-muted)]">{hint}</p>
      )}
    </div>
  );
}

function LedgerBlock({ pnl, live }: { pnl: LedgerPnL; live: boolean }) {
  const settled = pnl.wins + pnl.losses;

  return (
    <div className="rounded-lg border border-[var(--border-color)] p-4">
      <div className="flex items-center justify-between">
        <h4 className="text-xs font-semibold uppercase tracking-wider text-[var(--text-secondary)]">
          {live ? "Live — real funds" : "Paper — simulated"}
        </h4>
        <span
          className="rounded-full px-2 py-0.5 text-[10px] font-bold"
          style={{
            background: live ? "rgba(239,68,68,.15)" : "rgba(148,163,184,.15)",
            color: live ? "var(--accent-red)" : "var(--text-muted)",
          }}
        >
          {pnl.ledger}
        </span>
      </div>

      <div className="mt-3 grid grid-cols-2 gap-2 lg:grid-cols-4">
        <Stat
          label="Realised P&L"
          value={`${sol(pnl.realized_pnl_sol)} SOL`}
          color={pnlColor(pnl.realized_pnl_sol)}
          hint={`${pnl.closed_positions} closed`}
        />
        <Stat
          label="Unrealised P&L"
          value={
            pnl.unrealized_pnl_sol === null
              ? "—"
              : `${sol(pnl.unrealized_pnl_sol)} SOL`
          }
          color={pnlColor(pnl.unrealized_pnl_sol)}
          hint={
            pnl.unrealized_pnl_sol === null
              ? "not priceable"
              : `${pnl.marked_positions} of ${pnl.open_positions} marked`
          }
        />
        <Stat
          label="Total P&L"
          value={
            pnl.total_pnl_sol === null ? "—" : `${sol(pnl.total_pnl_sol)} SOL`
          }
          color={pnlColor(pnl.total_pnl_sol)}
          hint={pnl.total_pnl_sol === null ? "incomplete" : undefined}
        />
        <Stat
          label="Invested"
          value={`${plainSol(pnl.invested_sol)} SOL`}
          hint={`${pnl.open_positions} open`}
        />
      </div>

      <div className="mt-2 grid grid-cols-2 gap-2 lg:grid-cols-4">
        <Stat
          label="Win rate"
          value={pnl.win_rate === null ? "—" : `${pnl.win_rate.toFixed(1)}%`}
          hint={settled ? `${pnl.wins}W / ${pnl.losses}L` : "no settled trades"}
        />
        <Stat
          label="Portfolio value"
          value={
            pnl.marked_value_sol === null
              ? "—"
              : `${plainSol(pnl.marked_value_sol)} SOL`
          }
          hint={
            pnl.unmarked_positions > 0
              ? `excludes ${pnl.unmarked_positions} unpriced`
              : undefined
          }
        />
        <Stat
          label="Best trade"
          value={
            pnl.best_trade_sol === null
              ? "—"
              : `${sol(pnl.best_trade_sol)} SOL`
          }
          color={pnlColor(pnl.best_trade_sol)}
        />
        <Stat
          label="Worst trade"
          value={
            pnl.worst_trade_sol === null
              ? "—"
              : `${sol(pnl.worst_trade_sol)} SOL`
          }
          color={pnlColor(pnl.worst_trade_sol)}
        />
      </div>

      {/* Why a figure is missing, in the user's view — not in a log. */}
      {pnl.notes.length > 0 && (
        <div className="mt-3 rounded border border-[var(--accent-yellow)]/30 bg-[var(--accent-yellow)]/5 px-3 py-2">
          {pnl.notes.map((n) => (
            <p key={n} className="text-[11px] text-[var(--text-muted)]">
              {n}
            </p>
          ))}
        </div>
      )}
    </div>
  );
}

export function CopyPerformancePanel() {
  const { data, error } = useSWR<{ pnl: CopyTradingPnL }>(
    "/api/portfolio/overview",
    fetcher,
    // Aggregated P&L across both ledgers — moves on a fill, not faster.
    { refreshInterval: STEADY_MS }
  );

  if (error) {
    return (
      <div className="rounded-xl border border-[var(--accent-red)] bg-[var(--accent-red)]/10 p-4">
        <p className="text-sm font-medium text-[var(--accent-red)]">
          Cannot load copy-trading performance
        </p>
        <p className="mt-1 text-xs text-[var(--text-secondary)]">
          {error instanceof ApiError ? error.message : String(error)}
        </p>
      </div>
    );
  }

  if (!data?.pnl) {
    return (
      <div className="rounded-xl border border-[var(--border-color)] bg-[var(--bg-card)] p-4">
        <p className="text-sm text-[var(--text-muted)]">
          Loading performance…
        </p>
      </div>
    );
  }

  const { paper, live, executions, combined } = data.pnl;

  return (
    <div className="rounded-xl border border-[var(--border-color)] bg-[var(--bg-card)] p-6">
      <h3 className="text-sm font-semibold uppercase tracking-wider text-[var(--text-muted)]">
        My Copy-Trading Performance
      </h3>

      <div className="mt-4 grid gap-3 xl:grid-cols-2">
        <LedgerBlock pnl={live} live />
        <LedgerBlock pnl={paper} live={false} />
      </div>

      {/* Execution outcomes. UNKNOWN gets its own tile deliberately —
          it is not a failure, and it may be an unrecorded position.

          THESE COUNT LIVE BROADCASTS ONLY, and the heading now says so.
          They are sourced from the `executions` table, which records
          the lifecycle of a real transaction: signed, sent, confirmed
          or not. A PAPER fill has no such lifecycle — nothing is
          broadcast, nothing can fail — so it writes a `paper_orders`
          row and never appears here.

          All five reading zero was therefore correct and not a broken
          counter: no live trade has ever been submitted. Unlabelled,
          next to a populated PAPER panel, it read as a fault. */}
      <div className="mt-4">
        <h4 className="text-xs font-semibold uppercase tracking-wider text-[var(--text-secondary)]">
          Execution outcomes{" "}
          <span className="font-normal normal-case text-[var(--text-muted)]">
            — live broadcasts only
          </span>
        </h4>
        <p className="mt-1 text-[11px] text-[var(--text-muted)]">
          {paper.closed_positions || paper.open_positions ? (
            <>
              Zero here is expected while trading is simulated: paper fills
              are recorded as orders, not broadcasts. Paper activity is in
              the panel above.
            </>
          ) : (
            <>
              Counts real transactions signed and sent on chain.
            </>
          )}
        </p>
        <div className="mt-2 grid grid-cols-2 gap-2 lg:grid-cols-5">
          <Stat label="Attempted" value={String(executions.attempted)} />
          <Stat
            label="Confirmed"
            value={String(executions.confirmed)}
            color="var(--accent-green)"
          />
          <Stat
            label="Failed"
            value={String(executions.failed)}
            color={executions.failed ? "var(--accent-red)" : undefined}
          />
          <Stat
            label="Refused"
            value={String(executions.refused)}
            hint="risk or caps"
          />
          <Stat
            label="Unknown"
            value={String(executions.unknown)}
            color={executions.unknown ? "var(--accent-yellow)" : undefined}
            hint="sent, unconfirmed"
          />
        </div>
      </div>

      <p className="mt-4 text-[11px] text-[var(--text-muted)]">
        {combined.note}
      </p>
    </div>
  );
}
