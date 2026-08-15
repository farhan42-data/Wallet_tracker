"use client";

export default function AnalyticsPage() {
  return (
    <div className="space-y-6">
      <div>
        <h2 className="text-xl font-bold text-[var(--text-primary)]">
          Analytics & Performance
        </h2>
        <p className="text-sm text-[var(--text-muted)]">
          Performance attribution, latency analysis, and execution quality
        </p>
      </div>

      {/* Performance Attribution (§37) */}
      <div className="rounded-xl border border-[var(--border-color)] bg-[var(--bg-card)] p-6">
        <h3 className="text-sm font-semibold uppercase tracking-wider text-[var(--text-muted)]">
          Performance Attribution
        </h3>
        <p className="mt-2 text-xs text-[var(--text-muted)]">
          Separates performance into source-wallet edge, execution effect, and
          decision effect.
        </p>
        <div className="mt-4 flex items-center justify-center py-8">
          <p className="text-sm text-[var(--text-muted)]">
            No trade data available yet for attribution analysis.
          </p>
        </div>
      </div>

      {/* Latency Analysis */}
      <div className="rounded-xl border border-[var(--border-color)] bg-[var(--bg-card)] p-6">
        <h3 className="text-sm font-semibold uppercase tracking-wider text-[var(--text-muted)]">
          Latency & Slippage
        </h3>
        <div className="mt-4 flex items-center justify-center py-8">
          <p className="text-sm text-[var(--text-muted)]">
            Latency sensitivity analysis will appear here after backtests or
            paper trades.
          </p>
        </div>
      </div>
    </div>
  );
}
