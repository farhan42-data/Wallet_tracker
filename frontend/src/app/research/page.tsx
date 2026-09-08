"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import useSWR from "swr";
import {
  ApiError,
  BacktestComparison,
  BacktestResult,
  BacktestRow,
  BacktestTradeRow,
  createBacktest,
  getBacktestComparison,
  getBacktestResult,
  getBacktestTrades,
  getBacktests,
  getTrackedWallets,
} from "@/lib/api";
import { cn } from "@/lib/utils";
import { SLOW_MS, STEADY_MS } from "@/lib/swr";

const POLL_INTERVAL_MS = 2000;
const POLL_TIMEOUT_MS = 30 * 60 * 1000; // §12

type RunState = "idle" | "queued" | "running" | "completed" | "failed" | "timeout";

const SCENARIO_ORDER = [
  "perfect",
  "naive_delayed",
  "intelligent",
  "conservative",
  "adversarial",
];

const SCENARIO_LABEL: Record<string, string> = {
  perfect: "Perfect (theoretical bound)",
  naive_delayed: "Naive Delayed",
  // §58: deterministic, so not called "AI".
  intelligent: "Intelligent Copy",
  conservative: "Conservative",
  adversarial: "Adversarial (stress test)",
};

function num(v: number | null | undefined, digits = 2, suffix = ""): string {
  if (v === null || v === undefined || Number.isNaN(v)) return "—";
  return `${v.toFixed(digits)}${suffix}`;
}

function Stat({ label, value, tone }: { label: string; value: string; tone?: string }) {
  return (
    <div className="rounded-lg border border-[var(--border-color)] bg-[var(--bg-tertiary)] px-3 py-2">
      <p className="text-[10px] uppercase tracking-wider text-[var(--text-muted)]">
        {label}
      </p>
      <p className={cn("mono mt-1 text-sm font-semibold", tone || "text-[var(--text-primary)]")}>
        {value}
      </p>
    </div>
  );
}

export default function ResearchPage() {
  const { data: walletData } = useSWR("wallets-for-research", getTrackedWallets, {
    // A wallet added on another tab must show up here as a choice.
    refreshInterval: SLOW_MS,
  });
  const { data: previousRuns, mutate: refreshRuns } = useSWR<{
    backtests: BacktestRow[];
    total: number;
  }>("backtests-list", getBacktests, { refreshInterval: STEADY_MS });

  const today = new Date();
  const yearAgo = new Date(today.getTime() - 365 * 86400000);

  const [walletAddress, setWalletAddress] = useState("");
  const [startDate, setStartDate] = useState(yearAgo.toISOString().slice(0, 10));
  const [endDate, setEndDate] = useState(today.toISOString().slice(0, 10));
  const [capitalSol, setCapitalSol] = useState("10");
  const [latency, setLatency] = useState("2");
  const [slippage, setSlippage] = useState("100");
  const [feeBps, setFeeBps] = useState("30");
  const [copyMode, setCopyMode] = useState("intelligent");

  const [runState, setRunState] = useState<RunState>("idle");
  const [activeId, setActiveId] = useState<string | null>(null);
  const [result, setResult] = useState<BacktestResult | null>(null);
  const [comparison, setComparison] = useState<BacktestComparison | null>(null);
  const [trades, setTrades] = useState<BacktestTradeRow[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [tab, setTab] = useState<"overview" | "comparison" | "trades" | "equity">("overview");

  const pollTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const pollStarted = useRef<number>(0);

  useEffect(() => () => {
    if (pollTimer.current) clearTimeout(pollTimer.current);
  }, []);

  const loadDetails = useCallback(async (id: string) => {
    const [cmp, trd] = await Promise.allSettled([
      getBacktestComparison(id),
      getBacktestTrades(id, 200),
    ]);
    if (cmp.status === "fulfilled") setComparison(cmp.value);
    if (trd.status === "fulfilled") setTrades(trd.value.trades);
  }, []);

  /** Poll until completed/failed, with a hard timeout (§12). */
  const poll = useCallback(
    async (id: string) => {
      if (Date.now() - pollStarted.current > POLL_TIMEOUT_MS) {
        setRunState("timeout");
        setError(
          "Backtest status could not be confirmed within 30 minutes. It may " +
            "still be running on the server — check the previous runs list."
        );
        return;
      }

      try {
        const r = await getBacktestResult(id);
        setResult(r);

        if (r.status === "completed") {
          setRunState("completed");
          await loadDetails(id);
          refreshRuns();
          return;
        }
        if (r.status === "failed") {
          setRunState("failed");
          setError(r.error || "Backtest failed without a recorded reason.");
          refreshRuns();
          return;
        }

        setRunState(r.status === "queued" ? "queued" : "running");
        pollTimer.current = setTimeout(() => poll(id), POLL_INTERVAL_MS);
      } catch (e) {
        setRunState("failed");
        setError(e instanceof ApiError ? e.message : String(e));
      }
    },
    [loadDetails, refreshRuns]
  );

  async function onRun() {
    setError(null);
    setResult(null);
    setComparison(null);
    setTrades([]);

    // §11: validate before submitting.
    const addr = walletAddress.trim();
    if (!addr) return setError("Select or enter a wallet address.");
    if (!startDate || !endDate) return setError("Both dates are required.");
    if (new Date(endDate) <= new Date(startDate))
      return setError("End date must be after the start date.");
    const cap = parseFloat(capitalSol);
    if (!(cap > 0)) return setError("Capital must be greater than zero.");
    const lat = parseFloat(latency);
    if (!(lat >= 0)) return setError("Latency cannot be negative.");
    const slip = parseInt(slippage, 10);
    if (!(slip >= 0)) return setError("Slippage cannot be negative.");

    setRunState("queued");
    try {
      const created = await createBacktest({
        wallet_addresses: [addr],
        date_range_start: new Date(startDate).toISOString(),
        date_range_end: new Date(endDate).toISOString(),
        initial_capital_sol: cap,
        copy_mode: copyMode,
        latency_seconds: lat,
        slippage_bps: slip,
        fee_bps: parseInt(feeBps, 10) || 0,
        name: `${copyMode} · ${addr.slice(0, 6)}…`,
      });
      setActiveId(created.id);
      pollStarted.current = Date.now();
      poll(created.id);
    } catch (e) {
      setRunState("failed");
      setError(e instanceof ApiError ? e.message : String(e));
    }
  }

  async function openPrevious(id: string) {
    setError(null);
    setActiveId(id);
    setTab("overview");
    try {
      const r = await getBacktestResult(id);
      setResult(r);
      setRunState(r.status === "completed" ? "completed" : (r.status as RunState));
      if (r.status === "failed") setError(r.error);
      await loadDetails(id);
    } catch (e) {
      setError(e instanceof ApiError ? e.message : String(e));
    }
  }

  const busy = runState === "queued" || runState === "running";
  const buttonLabel =
    runState === "queued" ? "Queued…" :
    runState === "running" ? "Running historical replay…" :
    "🔬 Run Backtest";

  const m = result?.metrics;

  return (
    <div className="space-y-6">
      <div>
        <h2 className="text-xl font-bold text-[var(--text-primary)]">Research</h2>
        <p className="text-sm text-[var(--text-muted)]">
          Historical replay against real observed price prints
        </p>
      </div>

      {/* ── Configuration ── */}
      <div className="rounded-xl border border-[var(--border-color)] bg-[var(--bg-card)] p-6">
        <h3 className="text-sm font-semibold uppercase tracking-wider text-[var(--text-muted)]">
          Experiment
        </h3>

        <div className="mt-4 grid gap-4 lg:grid-cols-3">
          <div className="lg:col-span-2">
            <label className="text-xs font-medium text-[var(--text-secondary)]">
              Wallet
            </label>
            <select
              value={walletAddress}
              onChange={(e) => setWalletAddress(e.target.value)}
              disabled={busy}
              className="mt-1 w-full rounded-lg border border-[var(--border-color)] bg-[var(--bg-primary)] px-3 py-2 font-mono text-xs text-[var(--text-primary)] disabled:opacity-50"
            >
              <option value="">Select a tracked wallet…</option>
              {(walletData?.wallets ?? []).map((w) => (
                <option key={w.id} value={w.address}>
                  {w.address}
                  {w.history_ingested ? "" : "  (not ingested)"}
                </option>
              ))}
            </select>
          </div>
          <div>
            <label className="text-xs font-medium text-[var(--text-secondary)]">
              Capital (SOL)
            </label>
            <input
              type="number" step="0.1" value={capitalSol}
              onChange={(e) => setCapitalSol(e.target.value)} disabled={busy}
              className="mt-1 w-full rounded-lg border border-[var(--border-color)] bg-[var(--bg-primary)] px-3 py-2 text-sm text-[var(--text-primary)] disabled:opacity-50"
            />
          </div>

          <div>
            <label className="text-xs font-medium text-[var(--text-secondary)]">Start</label>
            <input type="date" value={startDate} onChange={(e) => setStartDate(e.target.value)} disabled={busy}
              className="mt-1 w-full rounded-lg border border-[var(--border-color)] bg-[var(--bg-primary)] px-3 py-2 text-sm text-[var(--text-primary)] disabled:opacity-50" />
          </div>
          <div>
            <label className="text-xs font-medium text-[var(--text-secondary)]">End</label>
            <input type="date" value={endDate} onChange={(e) => setEndDate(e.target.value)} disabled={busy}
              className="mt-1 w-full rounded-lg border border-[var(--border-color)] bg-[var(--bg-primary)] px-3 py-2 text-sm text-[var(--text-primary)] disabled:opacity-50" />
          </div>
          <div>
            <label className="text-xs font-medium text-[var(--text-secondary)]">Strategy</label>
            <select value={copyMode} onChange={(e) => setCopyMode(e.target.value)} disabled={busy}
              className="mt-1 w-full rounded-lg border border-[var(--border-color)] bg-[var(--bg-primary)] px-3 py-2 text-sm text-[var(--text-primary)] disabled:opacity-50">
              {SCENARIO_ORDER.map((s) => (
                <option key={s} value={s}>{SCENARIO_LABEL[s]}</option>
              ))}
            </select>
          </div>

          <div>
            <label className="text-xs font-medium text-[var(--text-secondary)]">Latency (s)</label>
            <input type="number" step="0.5" value={latency} onChange={(e) => setLatency(e.target.value)} disabled={busy}
              className="mt-1 w-full rounded-lg border border-[var(--border-color)] bg-[var(--bg-primary)] px-3 py-2 text-sm text-[var(--text-primary)] disabled:opacity-50" />
          </div>
          <div>
            <label className="text-xs font-medium text-[var(--text-secondary)]">Slippage (bps)</label>
            <input type="number" value={slippage} onChange={(e) => setSlippage(e.target.value)} disabled={busy}
              className="mt-1 w-full rounded-lg border border-[var(--border-color)] bg-[var(--bg-primary)] px-3 py-2 text-sm text-[var(--text-primary)] disabled:opacity-50" />
          </div>
          <div>
            <label className="text-xs font-medium text-[var(--text-secondary)]">Fees (bps)</label>
            <input type="number" value={feeBps} onChange={(e) => setFeeBps(e.target.value)} disabled={busy}
              className="mt-1 w-full rounded-lg border border-[var(--border-color)] bg-[var(--bg-primary)] px-3 py-2 text-sm text-[var(--text-primary)] disabled:opacity-50" />
          </div>
        </div>

        <div className="mt-5 flex items-center gap-4">
          <button
            onClick={onRun}
            disabled={busy}
            className="rounded-lg bg-[var(--accent-purple)] px-5 py-2.5 text-sm font-semibold text-white hover:opacity-90 disabled:opacity-50"
          >
            {buttonLabel}
          </button>
          {busy && (
            <span className="text-xs text-[var(--text-muted)]">
              {result?.progress?.stage ?? "Starting…"}
              {result?.progress?.processed_trades != null &&
                ` · ${result.progress.processed_trades}/${result.progress.total_trades ?? "?"} trades`}
            </span>
          )}
          {runState === "completed" && (
            <span className="text-xs font-medium text-[var(--accent-green)]">
              Backtest complete
            </span>
          )}
        </div>

        {error && (
          <div className="mt-4 rounded-lg border border-[var(--accent-red)] bg-[var(--accent-red)]/10 px-4 py-3">
            <p className="text-sm font-medium text-[var(--accent-red)]">
              {runState === "timeout" ? "Status unconfirmed" : "Backtest failed"}
            </p>
            <p className="mt-1 text-xs text-[var(--text-secondary)]">{error}</p>
            <button onClick={onRun} className="mt-2 text-xs font-medium text-[var(--accent-blue)]">
              Retry
            </button>
          </div>
        )}
      </div>

      {/* ── Results ── */}
      {result && runState === "completed" && (
        <div className="rounded-xl border border-[var(--border-color)] bg-[var(--bg-card)] p-6">
          <div className="flex flex-wrap items-center gap-2 border-b border-[var(--border-color)] pb-3">
            {(["overview", "comparison", "trades", "equity"] as const).map((t) => (
              <button key={t} onClick={() => setTab(t)}
                className={cn(
                  "rounded-lg px-3 py-1.5 text-xs font-medium capitalize",
                  tab === t
                    ? "bg-[var(--accent-blue)]/15 text-[var(--accent-blue)]"
                    : "text-[var(--text-muted)] hover:text-[var(--text-secondary)]"
                )}>
                {t}
              </button>
            ))}
          </div>

          {tab === "overview" && (
            <div className="mt-4 space-y-4">
              <div className="grid gap-3 sm:grid-cols-3 lg:grid-cols-4">
                <Stat label="Net P&L (SOL)" value={num(m?.net_pnl, 4)}
                  tone={(m?.net_pnl ?? 0) >= 0 ? "text-[var(--accent-green)]" : "text-[var(--accent-red)]"} />
                <Stat label="Return" value={num(m?.total_return_pct, 2, "%")}
                  tone={(m?.total_return_pct ?? 0) >= 0 ? "text-[var(--accent-green)]" : "text-[var(--accent-red)]"} />
                <Stat label="Initial capital" value={num(result.initial_capital_sol, 4, " SOL")} />
                <Stat label="Final capital" value={num(m?.final_capital_sol, 4, " SOL")} />
                <Stat label="Source trades" value={String(m?.total_source_trades ?? "—")} />
                <Stat label="Copied" value={String(m?.copied_trades ?? "—")} />
                <Stat label="Skipped" value={String(m?.skipped_trades ?? "—")} />
                <Stat label="Win rate" value={num(m?.win_rate, 1, "%")} />
                <Stat label="Profit factor" value={num(m?.profit_factor, 2)} />
                <Stat label="Expectancy" value={num(m?.expectancy, 2, "%")} />
                <Stat label="Max drawdown" value={num(m?.max_drawdown_pct, 2, "%")} />
                <Stat label="Data quality" value={num(result.data_quality_score, 1, "/100")} />
              </div>

              <div>
                <p className="text-xs font-semibold uppercase tracking-wider text-[var(--text-muted)]">
                  Execution
                </p>
                <div className="mt-2 grid gap-3 sm:grid-cols-4">
                  <Stat label="Avg entry deviation" value={num(m?.avg_entry_deviation_pct, 3, "%")} />
                  <Stat label="Execution drag" value={num(m?.avg_execution_drag_pct, 2, " pp")}
                    tone="text-[var(--accent-red)]" />
                  <Stat label="Slippage" value={num(m?.avg_slippage_bps, 0, " bps")} />
                  <Stat label="Latency" value={num((m?.avg_detection_latency_ms ?? 0) / 1000, 2, " s")} />
                </div>
              </div>

              {result.data_quality_details?.warning ? (
                <div className="rounded-lg border border-[var(--accent-yellow)]/40 bg-[var(--accent-yellow)]/5 px-4 py-3">
                  <p className="text-xs text-[var(--accent-yellow)]">
                    {String(result.data_quality_details.warning)}
                  </p>
                </div>
              ) : null}
            </div>
          )}

          {tab === "comparison" && (
            <div className="mt-4 space-y-3">
              {!comparison?.strategies ? (
                <p className="py-6 text-center text-sm text-[var(--text-muted)]">
                  {comparison?.message ?? "No comparison available."}
                </p>
              ) : (
                <>
                  {comparison.headline_warning && (
                    <p className="rounded-lg border border-[var(--accent-yellow)]/40 bg-[var(--accent-yellow)]/5 px-3 py-2 text-xs text-[var(--accent-yellow)]">
                      {comparison.headline_warning}
                    </p>
                  )}
                  <div className="overflow-x-auto">
                    <table className="w-full text-sm">
                      <thead>
                        <tr className="border-b border-[var(--border-color)] text-left text-xs uppercase text-[var(--text-muted)]">
                          <th className="pb-2">Strategy</th>
                          <th className="pb-2 text-right">Return</th>
                          <th className="pb-2 text-right">Copied</th>
                          <th className="pb-2 text-right">Settled</th>
                          <th className="pb-2 text-right">Cohort ret.</th>
                          <th className="pb-2 text-right">Cohort DD</th>
                        </tr>
                      </thead>
                      <tbody>
                        {SCENARIO_ORDER.filter((k) => comparison.strategies?.[k]).map((k) => {
                          const s = comparison.strategies![k];
                          return (
                            <tr key={k} className="border-b border-[var(--border-color)]/50">
                              <td className="py-2">
                                {SCENARIO_LABEL[k]}
                                {s.is_theoretical_bound && (
                                  <span className="ml-2 rounded bg-[var(--text-muted)]/20 px-1.5 py-0.5 text-[10px] text-[var(--text-muted)]">
                                    NOT ACHIEVABLE
                                  </span>
                                )}
                              </td>
                              <td className={cn("py-2 text-right mono",
                                (s.return_pct ?? 0) >= 0 ? "text-[var(--accent-green)]" : "text-[var(--accent-red)]")}>
                                {num(s.return_pct, 2, "%")}
                              </td>
                              <td className="py-2 text-right mono">{s.copied ?? "—"}</td>
                              <td className="py-2 text-right mono">{s.settled ?? "—"}</td>
                              <td className="py-2 text-right mono">{num(s.cohort_return_pct, 2, "%")}</td>
                              <td className="py-2 text-right mono">{num(s.cohort_max_drawdown_pct, 2, "%")}</td>
                            </tr>
                          );
                        })}
                      </tbody>
                    </table>
                  </div>

                  {comparison.interpretation && (
                    <p className="text-xs text-[var(--text-muted)]">{comparison.interpretation}</p>
                  )}
                  {comparison.cohort_limitation && (
                    <p className="text-xs text-[var(--text-muted)]">{comparison.cohort_limitation}</p>
                  )}

                  {comparison.skip_analysis &&
                    Object.entries(comparison.skip_analysis).map(([name, sa]) => (
                      <div key={name}
                        className={cn("rounded-lg border px-4 py-3",
                          String(sa.verdict) === "FILTER_HURT"
                            ? "border-[var(--accent-red)]/40 bg-[var(--accent-red)]/5"
                            : "border-[var(--accent-green)]/40 bg-[var(--accent-green)]/5")}>
                        <p className="text-xs font-bold">
                          {String(sa.verdict)} — {SCENARIO_LABEL[name] ?? name}
                        </p>
                        <p className="mt-1 text-xs text-[var(--text-secondary)]">
                          {String(sa.explanation)}
                        </p>
                      </div>
                    ))}
                </>
              )}
            </div>
          )}

          {tab === "trades" && (
            <div className="mt-4 overflow-x-auto">
              {trades.length === 0 ? (
                <p className="py-6 text-center text-sm text-[var(--text-muted)]">
                  No trades recorded for this run.
                </p>
              ) : (
                <table className="w-full text-xs">
                  <thead>
                    <tr className="border-b border-[var(--border-color)] text-left uppercase text-[var(--text-muted)]">
                      <th className="pb-2">Time</th><th className="pb-2">Token</th>
                      <th className="pb-2">Decision</th>
                      <th className="pb-2 text-right">Src entry</th>
                      <th className="pb-2 text-right">Our entry</th>
                      <th className="pb-2 text-right">Src ret</th>
                      <th className="pb-2 text-right">Our ret</th>
                    </tr>
                  </thead>
                  <tbody>
                    {trades.slice(0, 100).map((t) => (
                      <tr key={t.id} className="border-b border-[var(--border-color)]/50">
                        <td className="py-1.5">
                          {t.source_entry_time ? new Date(t.source_entry_time).toLocaleString() : "—"}
                        </td>
                        <td className="py-1.5 font-mono">{(t.token_symbol ?? t.token_address).slice(0, 10)}</td>
                        <td className={cn("py-1.5 font-semibold",
                          t.decision === "COPY" ? "text-[var(--accent-green)]" : "text-[var(--text-muted)]")}>
                          {t.decision}
                        </td>
                        <td className="py-1.5 text-right mono">{t.source_entry_price?.toExponential(3) ?? "—"}</td>
                        <td className="py-1.5 text-right mono">{t.simulated_entry_price?.toExponential(3) ?? "—"}</td>
                        <td className="py-1.5 text-right mono">{num(t.source_return_pct, 1, "%")}</td>
                        <td className="py-1.5 text-right mono">{num(t.simulated_return_pct, 1, "%")}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
            </div>
          )}

          {tab === "equity" && (
            <div className="mt-4">
              {!result.equity_curve_points?.length ? (
                <p className="py-6 text-center text-sm text-[var(--text-muted)]">
                  No settled trades available for an equity curve.
                </p>
              ) : (
                <EquityCurve points={result.equity_curve_points} />
              )}
            </div>
          )}
        </div>
      )}

      {/* ── Previous runs ── */}
      <div className="rounded-xl border border-[var(--border-color)] bg-[var(--bg-card)] p-6">
        <h3 className="text-sm font-semibold uppercase tracking-wider text-[var(--text-muted)]">
          Previous Runs {previousRuns ? `(${previousRuns.total})` : ""}
        </h3>
        {!previousRuns ? (
          <p className="mt-4 text-sm text-[var(--text-muted)]">Loading…</p>
        ) : previousRuns.backtests.length === 0 ? (
          <p className="mt-4 py-4 text-center text-sm text-[var(--text-muted)]">
            No backtests run yet.
          </p>
        ) : (
          <div className="mt-4 overflow-x-auto">
            <table className="w-full text-xs">
              <thead>
                <tr className="border-b border-[var(--border-color)] text-left uppercase text-[var(--text-muted)]">
                  <th className="pb-2">Created</th><th className="pb-2">Wallet</th>
                  <th className="pb-2">Strategy</th><th className="pb-2">Status</th>
                  <th className="pb-2"></th>
                </tr>
              </thead>
              <tbody>
                {previousRuns.backtests.map((b) => (
                  <tr key={b.id} className={cn("border-b border-[var(--border-color)]/50",
                    activeId === b.id && "bg-[var(--accent-blue)]/5")}>
                    <td className="py-2">{b.created_at ? new Date(b.created_at).toLocaleString() : "—"}</td>
                    <td className="py-2 font-mono">{(b.wallet_addresses?.[0] ?? "—").slice(0, 10)}…</td>
                    <td className="py-2">{SCENARIO_LABEL[b.copy_mode] ?? b.copy_mode}</td>
                    <td className={cn("py-2 font-semibold",
                      b.status === "completed" ? "text-[var(--accent-green)]"
                        : b.status === "failed" ? "text-[var(--accent-red)]"
                        : "text-[var(--accent-yellow)]")}>
                      {b.status}
                    </td>
                    <td className="py-2 text-right">
                      <button onClick={() => openPrevious(b.id)}
                        className="rounded border border-[var(--border-color)] px-2 py-1 text-[var(--text-secondary)] hover:border-[var(--accent-blue)]">
                        Open
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </div>
  );
}

/** Minimal inline equity chart — no external chart dependency. */
function EquityCurve({
  points,
}: {
  points: { timestamp: string; equity_sol: number; drawdown_pct: number }[];
}) {
  const values = points.map((p) => p.equity_sol);
  const min = Math.min(...values);
  const max = Math.max(...values);
  const span = max - min || 1;
  const w = 800;
  const h = 200;

  const path = points
    .map((p, i) => {
      const x = (i / Math.max(1, points.length - 1)) * w;
      const y = h - ((p.equity_sol - min) / span) * h;
      return `${i === 0 ? "M" : "L"}${x.toFixed(1)},${y.toFixed(1)}`;
    })
    .join(" ");

  return (
    <div className="overflow-x-auto">
      <svg viewBox={`0 0 ${w} ${h}`} className="h-52 w-full">
        <path d={path} fill="none" stroke="var(--accent-blue)" strokeWidth="2" />
      </svg>
      <div className="mt-2 flex justify-between text-xs text-[var(--text-muted)]">
        <span>{points.length} settled trades</span>
        <span className="mono">
          {min.toFixed(4)} → {max.toFixed(4)} SOL
        </span>
      </div>
    </div>
  );
}
