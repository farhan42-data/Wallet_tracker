"use client";

import useSWR from "swr";
import {
  ApiError,
  getAnalyticsAttribution,
  getAnalyticsDecisions,
  getAnalyticsFilter,
  getAnalyticsLatency,
  getAnalyticsOverview,
  getAnalyticsTail,
  getAnalyticsWallets,
} from "@/lib/api";
import { cn } from "@/lib/utils";

const REFRESH_MS = 15000;

function n(v: number | null | undefined, d = 2, suffix = ""): string {
  if (v === null || v === undefined || Number.isNaN(v)) return "—";
  return `${v.toFixed(d)}${suffix}`;
}

function tone(v: number | null | undefined): string {
  if (v === null || v === undefined) return "text-[var(--text-muted)]";
  return v >= 0 ? "text-[var(--accent-green)]" : "text-[var(--accent-red)]";
}

/** A metric that is genuinely unavailable renders as UNKNOWN, never 0. */
function Kpi({
  label, value, sub, color,
}: { label: string; value: string; sub?: string | null; color?: string }) {
  const unknown = value === "—" || value === "UNKNOWN";
  return (
    <div className="rounded-xl border border-[var(--border-color)] bg-[var(--bg-card)] p-4">
      <p className="text-[10px] uppercase tracking-wider text-[var(--text-muted)]">
        {label}
      </p>
      <p className={cn("mono mt-1.5 text-xl font-bold",
        unknown ? "text-[var(--text-muted)]" : color || "text-[var(--text-primary)]")}>
        {value}
      </p>
      {sub && <p className="mt-1 text-[10px] text-[var(--text-muted)]">{sub}</p>}
    </div>
  );
}

function Panel({
  title, children, note,
}: { title: string; children: React.ReactNode; note?: string | null }) {
  return (
    <div className="rounded-xl border border-[var(--border-color)] bg-[var(--bg-card)] p-5">
      <h3 className="text-sm font-semibold uppercase tracking-wider text-[var(--text-muted)]">
        {title}
      </h3>
      <div className="mt-3">{children}</div>
      {note && <p className="mt-3 text-[11px] text-[var(--text-muted)]">{note}</p>}
    </div>
  );
}

function NoData({ reason }: { reason: string }) {
  return (
    <div className="py-4">
      <p className="text-xs font-semibold text-[var(--text-muted)]">NO DATA</p>
      <p className="mt-1 text-xs text-[var(--text-muted)]">{reason}</p>
    </div>
  );
}

export default function AnalyticsPage() {
  const opts = { refreshInterval: REFRESH_MS };
  const { data: overview, error } = useSWR("an-overview", getAnalyticsOverview, opts);
  const { data: attribution } = useSWR("an-attr", getAnalyticsAttribution, opts);
  const { data: filter } = useSWR("an-filter", getAnalyticsFilter, opts);
  const { data: tail } = useSWR("an-tail", getAnalyticsTail, opts);
  const { data: decisions } = useSWR("an-dec", getAnalyticsDecisions, opts);
  const { data: latency } = useSWR("an-lat", getAnalyticsLatency, opts);
  const { data: wallets } = useSWR("an-wal", getAnalyticsWallets, opts);

  if (error) {
    return (
      <div className="rounded-xl border border-[var(--accent-red)] bg-[var(--accent-red)]/5 p-6">
        <h3 className="font-bold text-[var(--accent-red)]">Analytics unavailable</h3>
        <p className="mt-2 text-sm text-[var(--text-secondary)]">
          {error instanceof ApiError ? error.message : String(error)}
        </p>
        <p className="mt-2 text-xs text-[var(--text-muted)]">
          This is a backend error, not an absence of data.
        </p>
      </div>
    );
  }

  const bt = overview?.backtest;
  const btOk = bt && bt.data_available;

  return (
    <div className="space-y-6">
      <div>
        <h2 className="text-xl font-bold text-[var(--text-primary)]">Analytics</h2>
        <p className="text-sm text-[var(--text-muted)]">
          Computed from persisted PortfolioSimulator results — never recomputed
        </p>
      </div>

      {/* KPIs */}
      {!overview ? (
        <p className="text-sm text-[var(--text-muted)]">Loading…</p>
      ) : !btOk ? (
        <Panel title="Performance">
          <NoData reason={(bt as { unavailable_reason?: string })?.unavailable_reason
            ?? "No completed backtest."} />
        </Panel>
      ) : (
        <>
          <div className="grid gap-3 sm:grid-cols-3 lg:grid-cols-6">
            <Kpi label="Net P&L" value={n(bt.realized_pnl_sol, 4, " SOL")}
                 color={tone(bt.realized_pnl_sol)} />
            <Kpi label="Return" value={n(bt.return_pct, 2, "%")} color={tone(bt.return_pct)} />
            <Kpi label="Win Rate" value={n(bt.win_rate, 1, "%")} />
            <Kpi label="Profit Factor" value={n(bt.profit_factor, 2)} />
            <Kpi label="Expectancy" value={n(bt.expectancy_pct, 2, "%")} />
            <Kpi label="Max Drawdown" value={n(bt.max_drawdown_pct, 3, "%")}
                 color="text-[var(--accent-red)]" />
          </div>

          <div className="grid gap-3 sm:grid-cols-3 lg:grid-cols-6">
            <Kpi label="Initial Capital" value={n(bt.initial_capital_sol, 4, " SOL")} />
            <Kpi label="Final Capital" value={n(bt.final_capital_sol, 4, " SOL")} />
            <Kpi label="Unrealized P&L"
                 value={bt.unrealized_available ? n(bt.unrealized_pnl_sol, 4, " SOL") : "UNKNOWN"}
                 sub={bt.unrealized_available ? null : "not marked — not zero"} />
            <Kpi label="Funded Positions" value={String(bt.funded_positions ?? "—")}
                 sub={`${bt.copied_trades ?? "—"} copied`} />
            <Kpi label="Fees" value={n(bt.total_fees_sol, 5, " SOL")} />
            <Kpi label="Data Quality" value={n(bt.data_quality_score, 1, "/100")}
                 sub={bt.sample_warning ?? undefined} />
          </div>
        </>
      )}

      {/* Equity + drawdown */}
      {btOk && bt.equity_curve && bt.equity_curve.length > 0 && (
        <div className="grid gap-4 lg:grid-cols-2">
          <Panel title="Equity Curve">
            <Curve points={bt.equity_curve.map((p) => p.equity_sol)} color="var(--accent-blue)" />
            <p className="mt-2 text-[11px] text-[var(--text-muted)]">
              {bt.equity_curve.length} ledger events
            </p>
          </Panel>
          <Panel title="Drawdown">
            <Curve points={bt.equity_curve.map((p) => -(p.drawdown_pct ?? 0))}
                   color="var(--accent-red)" />
            <p className="mt-2 text-[11px] text-[var(--text-muted)]">
              max {n(bt.max_drawdown_pct, 3, "%")}
            </p>
          </Panel>
        </div>
      )}

      {/* Attribution */}
      <Panel title="Performance Attribution"
             note={attribution?.data_available ? attribution.methodology : null}>
        {!attribution ? <p className="text-xs text-[var(--text-muted)]">Loading…</p>
          : !attribution.data_available ? <NoData reason={attribution.unavailable_reason} />
          : (
          <div className="space-y-2">
            {attribution.steps.map((s) => (
              <div key={s.step}
                className="flex items-center justify-between rounded-lg border border-[var(--border-color)] px-3 py-2">
                <div>
                  <p className="text-sm text-[var(--text-secondary)]">
                    {s.label}
                    {s.is_theoretical && (
                      <span className="ml-2 rounded bg-[var(--text-muted)]/20 px-1.5 py-0.5 text-[9px] text-[var(--text-muted)]">
                        NOT ACHIEVABLE
                      </span>
                    )}
                  </p>
                  <p className="text-[10px] text-[var(--text-muted)]">{s.note}</p>
                </div>
                <p className={cn("mono text-sm font-bold", tone(s.return_pct))}>
                  {s.return_pct !== null && s.return_pct > 0 ? "+" : ""}
                  {n(s.return_pct, 2, "%")}
                </p>
              </div>
            ))}
            <div className="flex items-center justify-between rounded-lg border border-[var(--accent-blue)] bg-[var(--accent-blue)]/5 px-3 py-2">
              <p className="text-sm font-semibold text-[var(--text-primary)]">
                Final executable performance
              </p>
              <p className={cn("mono text-sm font-bold",
                tone(attribution.final_executable_return_pct))}>
                {n(attribution.final_executable_return_pct, 2, "%")}
              </p>
            </div>
          </div>
        )}
      </Panel>

      <div className="grid gap-4 lg:grid-cols-2">
        {/* Filter */}
        <Panel title="Intelligent Filter"
               note={filter?.data_available ? filter.identical_rules_note : null}>
          {!filter ? <p className="text-xs text-[var(--text-muted)]">Loading…</p>
            : !filter.data_available ? <NoData reason={filter.unavailable_reason} />
            : (
            <>
              <div className={cn("rounded-lg border px-3 py-2",
                filter.verdict === "FILTER_HURT"
                  ? "border-[var(--accent-red)] bg-[var(--accent-red)]/10"
                  : filter.verdict === "FILTER_HELPED"
                  ? "border-[var(--accent-green)] bg-[var(--accent-green)]/10"
                  : "border-[var(--border-color)]")}>
                <p className="text-sm font-bold">{filter.verdict}</p>
                <p className="mono text-xs">{n(filter.benefit_pct, 2, "% vs baseline")}</p>
              </div>
              <table className="mt-3 w-full text-xs">
                <thead>
                  <tr className="border-b border-[var(--border-color)] text-left text-[var(--text-muted)]">
                    <th className="pb-1">Strategy</th><th className="pb-1 text-right">Return</th>
                    <th className="pb-1 text-right">Funded</th><th className="pb-1 text-right">Win%</th>
                  </tr>
                </thead>
                <tbody>
                  {Object.entries(filter.comparison).map(([k, v]) => (
                    <tr key={k} className="border-b border-[var(--border-color)]/50">
                      <td className="py-1.5">{k}</td>
                      <td className={cn("py-1.5 text-right mono", tone(v.return_pct))}>
                        {n(v.return_pct, 2, "%")}
                      </td>
                      <td className="py-1.5 text-right mono">{v.funded_positions ?? "—"}</td>
                      <td className="py-1.5 text-right mono">{n(v.win_rate, 1, "%")}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
              <p className="mt-2 text-[11px] text-[var(--accent-yellow)]">{filter.warning}</p>
            </>
          )}
        </Panel>

        {/* Tail */}
        <Panel title="Fat-Tail Analysis"
               note={tail?.data_available ? tail.concentration_note : null}>
          {!tail ? <p className="text-xs text-[var(--text-muted)]">Loading…</p>
            : !tail.data_available ? <NoData reason={tail.unavailable_reason} />
            : (
            <div className="space-y-1.5">
              {[
                ["Median return", n(tail.median_return_pct, 2, "%")],
                ["Mean return", n(tail.mean_return_pct, 2, "%")],
                ["Largest winner", n(tail.largest_winner_sol, 5, " SOL")],
                ["Largest loser", n(tail.largest_loser_sol, 5, " SOL")],
                ["Top 1% of gross profit", n(tail.top_1pct_contribution, 1, "%")],
                ["Top 5% of gross profit", n(tail.top_5pct_contribution, 1, "%")],
                ["Top 10% of gross profit", n(tail.top_10pct_contribution, 1, "%")],
                ["Settled trades", String(tail.settled_trades)],
              ].map(([k, v]) => (
                <div key={k} className="flex justify-between text-xs">
                  <span className="text-[var(--text-muted)]">{k}</span>
                  <span className="mono text-[var(--text-secondary)]">{v}</span>
                </div>
              ))}
              {tail.median_return_pct !== null && tail.mean_return_pct !== null &&
               tail.median_return_pct < 0 && tail.mean_return_pct > 0 && (
                <p className="mt-2 rounded border border-[var(--accent-yellow)]/40 bg-[var(--accent-yellow)]/5 px-2 py-1.5 text-[11px] text-[var(--accent-yellow)]">
                  Median is negative while the mean is positive — the result
                  depends on a few large winners. A filter that raises win rate
                  by removing them destroys expectancy.
                </p>
              )}
              {tail.sample_warning && (
                <p className="text-[11px] text-[var(--accent-yellow)]">{tail.sample_warning}</p>
              )}
            </div>
          )}
        </Panel>
      </div>

      <div className="grid gap-4 lg:grid-cols-2">
        {/* Decisions */}
        <Panel title="Decision Distribution">
          {!decisions ? <p className="text-xs text-[var(--text-muted)]">Loading…</p>
            : !decisions.data_available ? <NoData reason={decisions.unavailable_reason} />
            : (
            <table className="w-full text-xs">
              <thead>
                <tr className="border-b border-[var(--border-color)] text-left text-[var(--text-muted)]">
                  <th className="pb-1">Decision</th><th className="pb-1 text-right">Count</th>
                  <th className="pb-1 text-right">%</th><th className="pb-1 text-right">P&L</th>
                  <th className="pb-1 text-right">Win%</th>
                </tr>
              </thead>
              <tbody>
                {Object.entries(decisions.by_decision).map(([k, v]) => (
                  <tr key={k} className="border-b border-[var(--border-color)]/50">
                    <td className="py-1.5 font-medium">{k}</td>
                    <td className="py-1.5 text-right mono">{v.count}</td>
                    <td className="py-1.5 text-right mono">{n(v.percentage, 1, "%")}</td>
                    <td className={cn("py-1.5 text-right mono", tone(v.realized_pnl_sol))}
                        title={v.note ?? undefined}>
                      {v.realized_pnl_sol === null ? "UNKNOWN" : n(v.realized_pnl_sol, 5)}
                    </td>
                    <td className="py-1.5 text-right mono">{n(v.win_rate, 1, "%")}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </Panel>

        {/* Latency */}
        <Panel title="Latency (measured)" note={latency?.note}>
          {!latency ? <p className="text-xs text-[var(--text-muted)]">Loading…</p> : (
            <table className="w-full text-xs">
              <thead>
                <tr className="border-b border-[var(--border-color)] text-left text-[var(--text-muted)]">
                  <th className="pb-1">Stage</th><th className="pb-1 text-right">n</th>
                  <th className="pb-1 text-right">P50</th><th className="pb-1 text-right">P95</th>
                  <th className="pb-1 text-right">P99</th>
                </tr>
              </thead>
              <tbody>
                {latency.stages.map((s) => (
                  <tr key={s.stage} className="border-b border-[var(--border-color)]/50">
                    <td className="py-1.5" title={s.unavailable_reason}>
                      {s.stage.replace(/_ms$/, "").replace(/_/g, " ")}
                    </td>
                    <td className="py-1.5 text-right mono">{s.observations}</td>
                    <td className="py-1.5 text-right mono">{n(s.p50, 0, "ms")}</td>
                    <td className="py-1.5 text-right mono">{n(s.p95, 0, "ms")}</td>
                    <td className="py-1.5 text-right mono">{n(s.p99, 0, "ms")}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </Panel>
      </div>

      {/* Wallets */}
      <Panel title="Wallet Performance"
             note="Scores are point-in-time — computed only from trades already closed at the snapshot instant.">
        {!wallets ? <p className="text-xs text-[var(--text-muted)]">Loading…</p>
          : !wallets.data_available ? <NoData reason={wallets.unavailable_reason} />
          : (
          <div className="overflow-x-auto">
            <table className="w-full text-xs">
              <thead>
                <tr className="border-b border-[var(--border-color)] text-left text-[var(--text-muted)]">
                  <th className="pb-1">Wallet</th><th className="pb-1 text-right">Score</th>
                  <th className="pb-1 text-right">L5</th><th className="pb-1 text-right">L10</th>
                  <th className="pb-1 text-right">L25</th><th className="pb-1 text-right">L50</th>
                  <th className="pb-1">Trend</th><th className="pb-1 text-right">Conf</th>
                  <th className="pb-1 text-right">P&L</th>
                </tr>
              </thead>
              <tbody>
                {(wallets.wallets as Record<string, never>[]).map((w, i) => (
                  <tr key={i} className="border-b border-[var(--border-color)]/50">
                    <td className="py-1.5 mono">{String(w.wallet_address).slice(0, 10)}…</td>
                    <td className="py-1.5 text-right mono">{n(w.overall_score, 1)}</td>
                    <td className="py-1.5 text-right mono">{n(w.last_5, 1)}</td>
                    <td className="py-1.5 text-right mono">{n(w.last_10, 1)}</td>
                    <td className="py-1.5 text-right mono">{n(w.last_25, 1)}</td>
                    <td className="py-1.5 text-right mono">{n(w.last_50, 1)}</td>
                    <td className={cn("py-1.5 text-[10px] font-semibold",
                      w.trend === "DETERIORATING" ? "text-[var(--accent-red)]"
                        : w.trend === "IMPROVING" ? "text-[var(--accent-green)]"
                        : "text-[var(--text-muted)]")}>
                      {w.trend ?? "—"}
                    </td>
                    <td className="py-1.5 text-right mono">{n(w.long_term_confidence, 0)}</td>
                    <td className={cn("py-1.5 text-right mono", tone(w.total_pnl_sol))}>
                      {n(w.total_pnl_sol, 3)}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Panel>
    </div>
  );
}

function Curve({ points, color }: { points: number[]; color: string }) {
  if (!points.length) return null;
  const min = Math.min(...points);
  const max = Math.max(...points);
  const span = max - min || 1;
  const w = 600, h = 120;
  const d = points
    .map((v, i) => {
      const x = (i / Math.max(1, points.length - 1)) * w;
      const y = h - ((v - min) / span) * h;
      return `${i === 0 ? "M" : "L"}${x.toFixed(1)},${y.toFixed(1)}`;
    })
    .join(" ");
  return (
    <svg viewBox={`0 0 ${w} ${h}`} className="h-28 w-full">
      <path d={d} fill="none" stroke={color} strokeWidth="2" />
    </svg>
  );
}
