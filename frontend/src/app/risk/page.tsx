"use client";

import { formatPct } from "@/lib/utils";

export default function RiskPage() {
  const limits = {
    max_position_pct: 2.0,
    max_token_exposure_pct: 5.0,
    max_total_exposure_pct: 25.0,
    max_daily_loss_pct: 5.0,
    max_slippage_bps: 500,
  };

  return (
    <div className="space-y-6">
      <div>
        <h2 className="text-xl font-bold text-[var(--text-primary)]">
          Risk Management
        </h2>
        <p className="text-sm text-[var(--text-muted)]">
          Exposure limits, risk events, and safety controls
        </p>
      </div>

      {/* Current Exposure */}
      <div className="grid grid-cols-2 gap-4 lg:grid-cols-4">
        <div className="rounded-xl border border-[var(--border-color)] bg-[var(--bg-card)] p-5">
          <p className="text-xs font-medium uppercase tracking-wider text-[var(--text-muted)]">
            Total Exposure
          </p>
          <p className="mono mt-2 text-2xl font-bold text-[var(--text-primary)]">
            0.0%
          </p>
          <p className="mt-1 text-xs text-[var(--text-muted)]">
            Limit: {limits.max_total_exposure_pct}%
          </p>
        </div>
        <div className="rounded-xl border border-[var(--border-color)] bg-[var(--bg-card)] p-5">
          <p className="text-xs font-medium uppercase tracking-wider text-[var(--text-muted)]">
            Max Position
          </p>
          <p className="mono mt-2 text-2xl font-bold text-[var(--text-primary)]">
            0.0%
          </p>
          <p className="mt-1 text-xs text-[var(--text-muted)]">
            Limit: {limits.max_position_pct}%
          </p>
        </div>
        <div className="rounded-xl border border-[var(--border-color)] bg-[var(--bg-card)] p-5">
          <p className="text-xs font-medium uppercase tracking-wider text-[var(--text-muted)]">
            Daily Loss
          </p>
          <p className="mono mt-2 text-2xl font-bold text-[var(--accent-green)]">
            0.0%
          </p>
          <p className="mt-1 text-xs text-[var(--text-muted)]">
            Limit: {limits.max_daily_loss_pct}%
          </p>
        </div>
        <div className="rounded-xl border border-[var(--border-color)] bg-[var(--bg-card)] p-5">
          <p className="text-xs font-medium uppercase tracking-wider text-[var(--text-muted)]">
            Risk Events Today
          </p>
          <p className="mono mt-2 text-2xl font-bold text-[var(--text-primary)]">
            0
          </p>
        </div>
      </div>

      {/* Risk Limits Configuration */}
      <div className="rounded-xl border border-[var(--border-color)] bg-[var(--bg-card)] p-6">
        <h3 className="text-sm font-semibold uppercase tracking-wider text-[var(--text-muted)]">
          Risk Limits
        </h3>
        <p className="mt-1 text-xs text-[var(--text-muted)]">
          The risk engine is deterministic. These limits cannot be overridden by
          AI decisions.
        </p>
        <div className="mt-4 grid gap-4 lg:grid-cols-2">
          {Object.entries(limits).map(([key, value]) => (
            <div
              key={key}
              className="flex items-center justify-between rounded-lg border border-[var(--border-color)] bg-[var(--bg-tertiary)] px-4 py-3"
            >
              <span className="text-sm text-[var(--text-secondary)]">
                {key.replace(/_/g, " ").replace("max ", "Max ").replace("pct", "%").replace("bps", " (bps)")}
              </span>
              <span className="mono text-sm font-bold text-[var(--text-primary)]">
                {value}
              </span>
            </div>
          ))}
        </div>
      </div>

      {/* Risk Events */}
      <div className="rounded-xl border border-[var(--border-color)] bg-[var(--bg-card)] p-6">
        <h3 className="text-sm font-semibold uppercase tracking-wider text-[var(--text-muted)]">
          Risk Events
        </h3>
        <div className="mt-4 flex items-center justify-center py-8">
          <p className="text-sm text-[var(--text-muted)]">No risk events</p>
        </div>
      </div>
    </div>
  );
}
