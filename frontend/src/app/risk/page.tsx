"use client";

/**
 * Risk Management (G2 §11).
 *
 * This page previously rendered hardcoded 0.0% for exposure, position and
 * daily loss, and 0 risk events — while the backend was already returning
 * nulls with an explicit reason. A zero here reads as "no risk", which is
 * the opposite of "we cannot measure your risk".
 *
 * Every value now comes from GET /api/portfolio/risk, and an unavailable
 * value is shown as UNKNOWN with the reason the backend gave.
 */

import useSWR from "swr";
import { getRiskOverview } from "@/lib/api";
import { formatPct } from "@/lib/utils";
import { STEADY_MS } from "@/lib/swr";

function Metric({
  label,
  value,
  suffix = "%",
  available,
}: {
  label: string;
  value: number | null | undefined;
  suffix?: string;
  available: boolean;
}) {
  const shown =
    available && value !== null && value !== undefined
      ? `${value.toFixed(2)}${suffix}`
      : "UNKNOWN";
  return (
    <div className="rounded-xl border border-[var(--border-color)] bg-[var(--bg-card)] p-5">
      <p className="text-xs font-medium uppercase tracking-wider text-[var(--text-muted)]">
        {label}
      </p>
      <p
        className={`mt-2 text-2xl font-bold ${
          shown === "UNKNOWN"
            ? "text-[var(--text-muted)]"
            : "text-[var(--text-primary)]"
        }`}
      >
        {shown}
      </p>
    </div>
  );
}

export default function RiskPage() {
  const { data, error, isLoading } = useSWR("risk-overview", getRiskOverview, {
    refreshInterval: STEADY_MS,
  });

  const available = Boolean(data?.exposure_available);

  return (
    <div className="space-y-6 p-8">
      <div>
        <h2 className="text-xl font-bold text-[var(--text-primary)]">
          Risk Management
        </h2>
        <p className="text-sm text-[var(--text-muted)]">
          Exposure limits, risk events, and safety controls
        </p>
      </div>

      {error && (
        <div className="rounded-lg border border-red-500/40 bg-red-500/10 p-3 text-sm text-red-300">
          Could not load risk data: {String((error as Error).message)}
        </div>
      )}

      {isLoading && !data && (
        <div className="rounded-xl border border-[var(--border-color)] bg-[var(--bg-card)] p-12 text-center text-sm text-[var(--text-muted)]">
          Loading risk data…
        </div>
      )}

      {data && !available && data.unavailable_reason && (
        <div className="rounded-lg border border-[var(--accent-yellow)]/40 bg-[var(--accent-yellow)]/5 px-4 py-3">
          <p className="text-xs font-medium text-[var(--accent-yellow)]">
            Exposure cannot currently be measured
          </p>
          <p className="mt-1 text-xs text-[var(--text-muted)]">
            {data.unavailable_reason}
          </p>
          <p className="mt-1 text-xs text-[var(--text-muted)]">
            The figures below read UNKNOWN rather than 0% — an unmeasurable
            exposure is not the same as no exposure.
          </p>
        </div>
      )}

      {data && (
        <>
          <div className="grid grid-cols-2 gap-4 lg:grid-cols-4">
            <Metric
              label="Total Exposure"
              value={data.total_exposure_pct}
              available={available}
            />
            <Metric
              label="Largest Position"
              value={data.max_position_pct}
              available={available}
            />
            <Metric
              label="Daily Loss"
              value={data.daily_loss_pct}
              available={available}
            />
            <Metric
              label="Positions At Risk"
              value={data.positions_at_risk}
              suffix=""
              available={available}
            />
          </div>

          <div className="rounded-xl border border-[var(--border-color)] bg-[var(--bg-card)] p-5">
            <p className="text-xs font-medium uppercase tracking-wider text-[var(--text-muted)]">
              Risk events today
            </p>
            <p className="mt-2 text-2xl font-bold text-[var(--text-primary)]">
              {data.risk_events_today}
            </p>
            <p className="mt-1 text-xs text-[var(--text-muted)]">
              Counted from persisted risk events — this one is measured, not
              inferred.
            </p>
          </div>

          <div className="rounded-xl border border-[var(--border-color)] bg-[var(--bg-card)] p-5">
            <h3 className="text-sm font-semibold text-[var(--text-primary)]">
              Configured limits
            </h3>
            <p className="mt-1 text-xs text-[var(--text-muted)]">
              Enforced by the risk engine. Read-only here — these come from
              server configuration.
            </p>
            <dl className="mt-4 space-y-2 text-sm">
              {Object.entries(data.limits ?? {}).map(([k, v]) => (
                <div key={k} className="flex justify-between gap-4">
                  <dt className="text-[var(--text-muted)]">
                    {k.replace(/_/g, " ")}
                  </dt>
                  <dd className="font-mono text-[var(--text-primary)]">
                    {typeof v === "number" ? formatPct(v) : String(v)}
                  </dd>
                </div>
              ))}
            </dl>
          </div>
        </>
      )}
    </div>
  );
}
