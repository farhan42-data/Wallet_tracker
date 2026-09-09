"use client";

import { useState } from "react";
import useSWR from "swr";
import {
  ApiError,
  TradingState,
  DecisionRow,
  getTradingState,
  setTradingMode,
  pauseTrading,
  resumeTrading,
  emergencyStop,
  clearEmergencyStop,
  cancelPending,
  getOpenPositions,
  getRecentDecisions,
} from "@/lib/api";
import { cn, modeEmoji } from "@/lib/utils";
import { TokenIcon } from "@/components/tokens/TokenIcon";
import { LIVE_MS, STEADY_MS } from "@/lib/swr";

const MODES = ["OFF", "PAPER", "SHADOW", "LIVE"] as const;

/** What each mode actually does, from the backend's own rules.
 *
 * SHADOW is the one nobody could describe. It is NOT "paper without
 * saving" in some vague sense — `portfolio_mutation_allowed()` blocks
 * exactly one thing in SHADOW: writing to the simulated book. Signals,
 * decisions, scores, risk verdicts and trade intents are all produced
 * and stored, identically to PAPER. Only `paper_orders` and
 * `paper_positions` are withheld.
 *
 * So SHADOW answers "what WOULD this system do?" without accumulating a
 * simulated portfolio whose P&L you then have to mentally discount.
 */
const MODE_DESCRIPTIONS: Record<string, string> = {
  OFF: "Wallets are still watched and trades still recorded, but no decision chain runs and nothing is copied.",
  PAPER:
    "Full simulation. A source BUY opens a simulated position at a modelled fill; a source SELL closes it. Keeps a book with P&L. No real money.",
  SHADOW:
    "Decisions only. Scores, risk verdicts and trade intents are produced and stored exactly as in PAPER, but NO simulated order or position is written — so you can see what it would do without building a simulated portfolio.",
  LIVE: "Real transactions signed by the delegated wallet and broadcast to Solana. Real money.",
};

export default function TradingPage() {
  const {
    data: state,
    error: stateError,
    isLoading,
    mutate,
  } = useSWR<TradingState>("trading-state", getTradingState, {
    refreshInterval: LIVE_MS,
  });

  const { data: positions, mutate: mutatePositions } = useSWR(
    "open-positions",
    getOpenPositions,
    { refreshInterval: STEADY_MS }
  );

  const { data: decisions } = useSWR<{ decisions: DecisionRow[] }>(
    "recent-decisions",
    () => getRecentDecisions(20),
    { refreshInterval: STEADY_MS }
  );

  const [busy, setBusy] = useState<string | null>(null);
  const [toast, setToast] = useState<{
    kind: "ok" | "err" | "warn";
    msg: string;
  } | null>(null);
  const [confirmLive, setConfirmLive] = useState(false);

  function notify(kind: "ok" | "err" | "warn", msg: string) {
    setToast({ kind, msg });
    setTimeout(() => setToast(null), 7000);
  }

  /** Wraps an action with busy state + error surfacing. */
  async function run(key: string, fn: () => Promise<unknown>, okMsg?: string) {
    setBusy(key);
    try {
      const result = await fn();
      await mutate();
      await mutatePositions();
      if (okMsg) notify("ok", okMsg);
      return result;
    } catch (e) {
      const msg = e instanceof ApiError ? e.message : String(e);
      notify("err", msg);
      return null;
    } finally {
      setBusy(null);
    }
  }

  async function onSelectMode(mode: string) {
    if (mode === state?.mode) return;
    if (mode === "LIVE") {
      setConfirmLive(true);
      return;
    }
    await run(`mode-${mode}`, () => setTradingMode(mode), `Trading mode set to ${mode}`);
  }

  async function onEmergencyStop(closePositions: boolean) {
    const res = await run(
      "estop",
      () => emergencyStop(closePositions),
      undefined
    );
    if (res && typeof res === "object" && "close_positions" in res) {
      const r = res as Awaited<ReturnType<typeof emergencyStop>>;
      if (r.close_positions?.status === "COULD_NOT_CONFIRM") {
        notify("warn", r.close_positions.message);
      } else {
        notify("ok", `Emergency stop active. ${r.message}`);
      }
    }
  }

  // ── Connection failure — say so loudly, never render fake data ──
  if (stateError) {
    return (
      <div className="rounded-xl border border-[var(--accent-red)] bg-[var(--accent-red)]/5 p-6">
        <h3 className="font-bold text-[var(--accent-red)]">
          Cannot reach the backend
        </h3>
        <p className="mt-2 text-sm text-[var(--text-secondary)]">
          {stateError instanceof ApiError
            ? stateError.message
            : String(stateError)}
        </p>
        <p className="mt-3 text-xs text-[var(--text-muted)]">
          Trading controls are unavailable until the API responds. Start the
          backend, then this page will recover automatically.
        </p>
      </div>
    );
  }

  const blocked = state ? !state.can_open_new_trades : true;

  return (
    <div className="space-y-6">
      <div className="flex items-start justify-between">
        <div>
          <h2 className="text-xl font-bold text-[var(--text-primary)]">
            Trading Control Center
          </h2>
          <p className="text-sm text-[var(--text-muted)]">
            All controls write authoritative backend state (§106)
          </p>
        </div>
        {isLoading && (
          <span className="text-xs text-[var(--text-muted)]">syncing…</span>
        )}
      </div>

      {toast && (
        <div
          className={cn(
            "rounded-lg border px-4 py-3 text-sm",
            toast.kind === "ok" &&
              "border-[var(--accent-green)] bg-[var(--accent-green)]/10 text-[var(--accent-green)]",
            toast.kind === "err" &&
              "border-[var(--accent-red)] bg-[var(--accent-red)]/10 text-[var(--accent-red)]",
            toast.kind === "warn" &&
              "border-[var(--accent-yellow)] bg-[var(--accent-yellow)]/10 text-[var(--accent-yellow)]"
          )}
        >
          {toast.msg}
        </div>
      )}

      {/* Emergency stop banner */}
      {state?.emergency_stop && (
        <div className="rounded-xl border border-[var(--accent-red)] bg-[var(--accent-red)]/10 p-5">
          <div className="flex items-center justify-between gap-4">
            <div>
              <h3 className="font-bold text-[var(--accent-red)]">
                ⚠️ EMERGENCY STOP ACTIVE
              </h3>
              <p className="mt-1 text-sm text-[var(--text-secondary)]">
                {state.emergency_stop_reason}
              </p>
              <p className="mt-1 text-xs text-[var(--text-muted)]">
                Since {new Date(state.emergency_stopped_at!).toLocaleString()} ·
                All new entries blocked
              </p>
            </div>
            <button
              onClick={() =>
                run("clear", clearEmergencyStop, "Emergency stop cleared")
              }
              disabled={busy === "clear"}
              className="shrink-0 rounded-lg border border-[var(--accent-red)] px-4 py-2 text-sm font-semibold text-[var(--accent-red)] hover:bg-[var(--accent-red)]/10 disabled:opacity-50"
            >
              {busy === "clear" ? "Clearing…" : "Clear Emergency Stop"}
            </button>
          </div>
        </div>
      )}

      {/* Trading mode (§76) */}
      <div className="rounded-xl border border-[var(--border-color)] bg-[var(--bg-card)] p-6">
        <div className="flex items-center justify-between">
          <h3 className="text-sm font-semibold uppercase tracking-wider text-[var(--text-muted)]">
            Trading Mode
          </h3>
          <span
            className={cn(
              "rounded-full px-3 py-1 text-xs font-bold",
              blocked
                ? "bg-[var(--accent-red)]/15 text-[var(--accent-red)]"
                : "bg-[var(--accent-green)]/15 text-[var(--accent-green)]"
            )}
          >
            {blocked ? "NEW ENTRIES BLOCKED" : "ACCEPTING ENTRIES"}
          </span>
        </div>

        <div className="mt-4 grid grid-cols-2 gap-3 sm:grid-cols-4">
          {MODES.map((mode) => {
            const active = state?.mode === mode;
            const isLive = mode === "LIVE";
            return (
              <button
                key={mode}
                onClick={() => onSelectMode(mode)}
                disabled={!!busy || isLoading}
                title={
                  isLive
                    ? "LIVE requires a reviewed secure signer — currently unavailable"
                    : undefined
                }
                className={cn(
                  "flex items-center justify-center gap-2 rounded-lg border px-4 py-3 text-sm font-semibold transition-colors disabled:opacity-50",
                  active
                    ? "border-[var(--accent-blue)] bg-[var(--accent-blue)]/10 text-[var(--accent-blue)]"
                    : "border-[var(--border-color)] text-[var(--text-secondary)] hover:border-[var(--text-muted)]",
                  isLive && !active && "border-dashed"
                )}
              >
                <span>{modeEmoji(mode)}</span>
                {busy === `mode-${mode}` ? "…" : mode}
              </button>
            );
          })}
        </div>

        {/* What the selected mode does. SHADOW in particular was
            impossible to distinguish from PAPER in the UI. */}
        {state?.mode && MODE_DESCRIPTIONS[state.mode] && (
          <p className="mt-3 rounded-lg border border-[var(--border-color)] bg-[var(--bg-tertiary)]/40 px-3 py-2 text-xs text-[var(--text-secondary)]">
            <span className="font-semibold">{state.mode}:</span>{" "}
            {MODE_DESCRIPTIONS[state.mode]}
          </p>
        )}

        {state && state.blocking_reasons.length > 0 && (
          <ul className="mt-4 space-y-1">
            {state.blocking_reasons.map((r) => (
              <li key={r} className="text-xs text-[var(--text-muted)]">
                • {r}
              </li>
            ))}
          </ul>
        )}
      </div>

      {/* Master controls (§77) */}
      <div className="grid grid-cols-2 gap-4 lg:grid-cols-4">
        <button
          onClick={() => run("pause", pauseTrading, "Trading paused")}
          disabled={!!busy || state?.is_paused}
          className="rounded-xl border border-[var(--border-color)] bg-[var(--bg-card)] p-4 text-center text-sm font-medium text-[var(--accent-yellow)] hover:border-[var(--accent-yellow)] disabled:opacity-40"
        >
          {busy === "pause" ? "Pausing…" : state?.is_paused ? "⏸ Paused" : "⏸ Pause Trading"}
        </button>

        <button
          onClick={() => run("resume", resumeTrading, "Trading resumed")}
          disabled={!!busy || (!state?.is_paused && !state?.emergency_stop)}
          className="rounded-xl border border-[var(--border-color)] bg-[var(--bg-card)] p-4 text-center text-sm font-medium text-[var(--accent-green)] hover:border-[var(--accent-green)] disabled:opacity-40"
        >
          {busy === "resume" ? "Resuming…" : "▶ Resume Trading"}
        </button>

        <button
          onClick={() =>
            run("cancel", async () => {
              const r = await cancelPending();
              notify("ok", r.message);
            })
          }
          disabled={!!busy}
          className="rounded-xl border border-[var(--border-color)] bg-[var(--bg-card)] p-4 text-center text-sm font-medium text-[var(--text-secondary)] hover:border-[var(--text-secondary)] disabled:opacity-40"
        >
          {busy === "cancel" ? "Cancelling…" : "✕ Cancel Pending"}
        </button>

        <button
          onClick={() => onEmergencyStop(false)}
          disabled={!!busy || state?.emergency_stop}
          className="rounded-xl border border-[var(--accent-red)] bg-[var(--accent-red)]/5 p-4 text-center text-sm font-bold text-[var(--accent-red)] hover:bg-[var(--accent-red)]/10 disabled:opacity-40"
        >
          {busy === "estop" ? "Stopping…" : "⚠️ EMERGENCY STOP"}
        </button>
      </div>

      {/* Open positions (§80) */}
      <div className="rounded-xl border border-[var(--border-color)] bg-[var(--bg-card)] p-6">
        <h3 className="text-sm font-semibold uppercase tracking-wider text-[var(--text-muted)]">
          Open Positions{" "}
          {positions ? `(${positions.total})` : ""}
        </h3>
        {!positions ? (
          <p className="mt-4 py-6 text-center text-sm text-[var(--text-muted)]">
            Loading…
          </p>
        ) : positions.total === 0 ? (
          <p className="mt-4 py-6 text-center text-sm text-[var(--text-muted)]">
            No open positions. Positions appear once PAPER or SHADOW mode
            produces a copied trade.
          </p>
        ) : (
          <div className="mt-4 overflow-x-auto">
            <table className="w-full text-sm">
              <thead>
                <tr className="border-b border-[var(--border-color)] text-left text-xs uppercase text-[var(--text-muted)]">
                  <th className="pb-2">Token</th>
                  <th className="pb-2">Entry</th>
                  <th className="pb-2">Value</th>
                  <th className="pb-2">P&L</th>
                  <th className="pb-2">Mode</th>
                </tr>
              </thead>
              <tbody>
                {/* Field names must match the API exactly.
                    This table read `entry_price_usd`, `entry_value_usd`,
                    `return_pct` and `is_paper` — none of which the
                    endpoint returns. The three values rendered "—", and
                    `is_paper` being undefined made every row fall to the
                    false branch and label a PAPER position "LIVE", on a
                    deployment where live execution has never run.
                    The API sends `entry_price_sol`, `market_value_sol`,
                    `unrealized_pnl_sol` and an explicit `mode`. */}
                {positions.positions.map((p) => {
                  const row = p as Record<string, string | number | boolean | null>;
                  const pnl = row.unrealized_pnl_sol;
                  const hasPnl = typeof pnl === "number";
                  return (
                    <tr
                      key={String(row.id)}
                      className="border-b border-[var(--border-color)]/50"
                    >
                      <td className="py-2">
                        <div className="flex items-center gap-2 font-medium">
                          <TokenIcon
                            src={row.token_icon as string | null}
                            symbol={row.token_symbol as string | null}
                            size={18}
                          />
                          {row.token_symbol
                            ? String(row.token_symbol)
                            : "unknown symbol"}
                        </div>
                        <div
                          className="font-mono text-[11px] text-[var(--text-muted)]"
                          title={String(row.token_address)}
                        >
                          {String(row.token_address).slice(0, 8)}…
                          {String(row.token_address).slice(-6)}
                        </div>
                      </td>
                      <td className="py-2 font-mono text-xs">
                        {typeof row.entry_price_sol === "number"
                          ? `${row.entry_price_sol.toFixed(9)} SOL`
                          : "—"}
                        <div className="text-[11px] text-[var(--text-muted)]">
                          {typeof row.notional_sol === "number"
                            ? `${row.notional_sol.toFixed(4)} SOL in`
                            : ""}
                        </div>
                      </td>
                      {/* Unmarked shows WHY, never a fabricated 0. */}
                      <td className="py-2 font-mono text-xs">
                        {typeof row.market_value_sol === "number" ? (
                          `${row.market_value_sol.toFixed(6)} SOL`
                        ) : (
                          <span
                            className="text-[var(--text-muted)]"
                            title={String(row.value_unavailable_reason ?? "")}
                          >
                            unpriced
                          </span>
                        )}
                      </td>
                      <td
                        className={cn(
                          "py-2 font-mono text-xs",
                          hasPnl && (pnl as number) >= 0
                            ? "text-[var(--accent-green)]"
                            : hasPnl
                              ? "text-[var(--accent-red)]"
                              : "text-[var(--text-muted)]"
                        )}
                      >
                        {hasPnl
                          ? `${(pnl as number) >= 0 ? "+" : ""}${(pnl as number).toFixed(6)} SOL`
                          : "—"}
                      </td>
                      <td className="py-2 text-xs">
                        <span className="rounded bg-[var(--bg-tertiary)] px-1.5 py-0.5">
                          {String(row.mode ?? "PAPER")}
                        </span>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </div>

      {/* Recent decisions */}
      <div className="rounded-xl border border-[var(--border-color)] bg-[var(--bg-card)] p-6">
        <h3 className="text-sm font-semibold uppercase tracking-wider text-[var(--text-muted)]">
          Recent Decisions
        </h3>
        {!decisions ? (
          <p className="mt-4 py-6 text-center text-sm text-[var(--text-muted)]">
            Loading…
          </p>
        ) : decisions.decisions.length === 0 ? (
          <p className="mt-4 py-6 text-center text-sm text-[var(--text-muted)]">
            No decisions yet. Decisions require the live wallet listener, which
            needs a Helius API key to be configured.
          </p>
        ) : (
          <div className="mt-4 space-y-2">
            {decisions.decisions.map((d) => (
              <div
                key={d.id}
                className="flex items-center justify-between rounded-lg border border-[var(--border-color)] px-3 py-2 text-sm"
              >
                <span className="font-mono text-xs">
                  {d.wallet_address.slice(0, 6)}… {d.side} {d.token_symbol}
                </span>
                <span
                  className={cn(
                    "rounded px-2 py-0.5 text-xs font-bold",
                    d.outcome === "COPY"
                      ? "bg-[var(--accent-green)]/15 text-[var(--accent-green)]"
                      : "bg-[var(--accent-red)]/15 text-[var(--accent-red)]"
                  )}
                >
                  {d.outcome} {d.copy_score != null && `· ${d.copy_score}`}
                </span>
              </div>
            ))}
          </div>
        )}
      </div>

      {/* LIVE confirmation dialog (§76) */}
      {confirmLive && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-4">
          <div className="w-full max-w-md rounded-xl border border-[var(--accent-red)] bg-[var(--bg-card)] p-6">
            <h3 className="text-lg font-bold text-[var(--accent-red)]">
              ⚠️ LIVE TRADING
            </h3>
            <p className="mt-3 text-sm text-[var(--text-secondary)]">
              Enabling LIVE would allow the system to submit real blockchain
              transactions with real funds.
            </p>
            <p className="mt-3 rounded-lg border border-[var(--border-color)] bg-[var(--bg-primary)] p-3 text-xs text-[var(--text-muted)]">
              The backend will reject this request: no reviewed secure signer is
              configured, and historical/paper/shadow validation has not been
              completed (§109, §120). This dialog is shown so the guard is
              visible rather than hidden.
            </p>
            <div className="mt-5 flex gap-3">
              <button
                onClick={() => setConfirmLive(false)}
                className="flex-1 rounded-lg border border-[var(--border-color)] px-4 py-2 text-sm font-medium text-[var(--text-secondary)]"
              >
                Cancel
              </button>
              <button
                onClick={async () => {
                  setConfirmLive(false);
                  await run("mode-LIVE", () => setTradingMode("LIVE", true));
                }}
                className="flex-1 rounded-lg border border-[var(--accent-red)] bg-[var(--accent-red)]/10 px-4 py-2 text-sm font-bold text-[var(--accent-red)]"
              >
                Attempt Enable
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
