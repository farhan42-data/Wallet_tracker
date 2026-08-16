"use client";

import { useState } from "react";
import useSWR from "swr";
import { ApiError, DetailedHealth, getDetailedHealth } from "@/lib/api";

export default function SettingsPage() {
  const [copyMode, setCopyMode] = useState("ai_filtered");
  const [minSkill, setMinSkill] = useState("60");
  const [maxDeviation, setMaxDeviation] = useState("5");
  const [maxPosition, setMaxPosition] = useState("2");

  return (
    <div className="space-y-6">
      <div>
        <h2 className="text-xl font-bold text-[var(--text-primary)]">
          Settings
        </h2>
        <p className="text-sm text-[var(--text-muted)]">
          Strategy, risk, execution, and system configuration
        </p>
      </div>

      {/* Wallet Connection (§85) */}
      <div className="rounded-xl border border-[var(--border-color)] bg-[var(--bg-card)] p-6">
        <h3 className="text-sm font-semibold uppercase tracking-wider text-[var(--text-muted)]">
          Execution Wallet
        </h3>
        <div className="mt-4">
          <button
            disabled
            title="Execution is disabled — no secure signer is configured"
            className="cursor-not-allowed rounded-lg bg-[var(--accent-purple)] px-4 py-2 text-sm font-medium text-white opacity-40"
          >
            Connect Phantom Wallet
          </button>
          <div className="mt-3 rounded-lg border border-[var(--accent-yellow)]/40 bg-[var(--accent-yellow)]/5 p-3">
            <p className="text-xs font-medium text-[var(--accent-yellow)]">
              Unavailable — execution is not enabled
            </p>
            <p className="mt-1 text-xs text-[var(--text-muted)]">
              Connecting a wallet is only useful once LIVE execution exists.
              LIVE is intentionally blocked until a secure signing architecture
              is reviewed (§109) and paper/shadow validation is complete. This
              button is disabled rather than hidden so the reason is visible.
            </p>
          </div>
          <p className="mt-2 text-xs text-[var(--text-muted)]">
            Your execution wallet would be used for live trading only. Tracked
            wallets are separate public observation targets — never confuse the
            two (§85).
          </p>
        </div>
      </div>

      {/* Strategy Configuration (§79) */}
      <div className="rounded-xl border border-[var(--border-color)] bg-[var(--bg-card)] p-6">
        <h3 className="text-sm font-semibold uppercase tracking-wider text-[var(--text-muted)]">
          Strategy Configuration
        </h3>
        <div className="mt-4 grid gap-4 lg:grid-cols-2">
          <div>
            <label className="text-xs font-medium text-[var(--text-secondary)]">
              Copy Mode
            </label>
            <select
              value={copyMode}
              onChange={(e) => setCopyMode(e.target.value)}
              className="mt-1 w-full rounded-lg border border-[var(--border-color)] bg-[var(--bg-primary)] px-3 py-2 text-sm text-[var(--text-primary)] focus:border-[var(--accent-blue)] focus:outline-none"
            >
              <option value="all_eligible">All Eligible Trades</option>
              <option value="ai_filtered">AI Filtered</option>
              <option value="consensus_only">Consensus Only</option>
            </select>
          </div>
          <div>
            <label className="text-xs font-medium text-[var(--text-secondary)]">
              Minimum Wallet Skill Score
            </label>
            <input
              type="number"
              value={minSkill}
              onChange={(e) => setMinSkill(e.target.value)}
              className="mt-1 w-full rounded-lg border border-[var(--border-color)] bg-[var(--bg-primary)] px-3 py-2 font-mono text-sm text-[var(--text-primary)] focus:border-[var(--accent-blue)] focus:outline-none"
            />
          </div>
          <div>
            <label className="text-xs font-medium text-[var(--text-secondary)]">
              Max Entry Deviation (%)
            </label>
            <input
              type="number"
              step="0.5"
              value={maxDeviation}
              onChange={(e) => setMaxDeviation(e.target.value)}
              className="mt-1 w-full rounded-lg border border-[var(--border-color)] bg-[var(--bg-primary)] px-3 py-2 font-mono text-sm text-[var(--text-primary)] focus:border-[var(--accent-blue)] focus:outline-none"
            />
          </div>
          <div>
            <label className="text-xs font-medium text-[var(--text-secondary)]">
              Max Position Size (%)
            </label>
            <input
              type="number"
              step="0.5"
              value={maxPosition}
              onChange={(e) => setMaxPosition(e.target.value)}
              className="mt-1 w-full rounded-lg border border-[var(--border-color)] bg-[var(--bg-primary)] px-3 py-2 font-mono text-sm text-[var(--text-primary)] focus:border-[var(--accent-blue)] focus:outline-none"
            />
          </div>
        </div>
        <div className="mt-4">
          <h4 className="text-xs font-medium text-[var(--text-secondary)]">
            Allowed Token Risk Levels
          </h4>
          <div className="mt-2 flex gap-4">
            {["LOW", "MEDIUM", "HIGH"].map((level) => (
              <label key={level} className="flex items-center gap-2">
                <input
                  type="checkbox"
                  defaultChecked={level !== "HIGH"}
                  className="rounded border-[var(--border-color)]"
                />
                <span className="text-sm text-[var(--text-secondary)]">
                  {level}
                </span>
              </label>
            ))}
          </div>
        </div>
        {/*
          G2 §12: there is no persistence path behind these controls — no
          API, no database write, no runtime reload. A button that only
          mutates React state while looking like it saves is worse than no
          button, so the save action is disabled and the controls are
          labelled for what they are: a preview of server configuration.
        */}
        <div className="mt-6 rounded-lg border border-[var(--accent-yellow)]/40 bg-[var(--accent-yellow)]/5 px-4 py-3">
          <p className="text-xs font-medium text-[var(--accent-yellow)]">
            Read-only — these values come from server configuration
          </p>
          <p className="mt-1 text-xs text-[var(--text-muted)]">
            Editing them here does not persist anywhere. Strategy parameters
            are set in server configuration and are deliberately not
            editable from the UI while the strategy is under research.
            Changing them would invalidate the frozen research cohorts.
          </p>
          <button
            disabled
            title="No persistence path exists — see the note above."
            className="mt-3 cursor-not-allowed rounded-lg bg-[var(--bg-tertiary)] px-4 py-2 text-sm font-medium text-[var(--text-muted)] opacity-60"
          >
            Save Strategy (disabled)
          </button>
        </div>
      </div>

      {/* System Health (§86) — live from GET /api/health/detailed */}
      <SystemHealthPanel />
    </div>
  );
}

const HEALTH_LABELS: Record<string, string> = {
  api: "API Server",
  database: "Database (Supabase)",
  redis: "Redis",
  blockchain_rpc: "Blockchain RPC",
  websocket_listener: "WebSocket Listener",
  decision_engine: "Decision Engine",
  risk_engine: "Risk Engine",
  execution: "Execution Service",
};

function dotColor(status: string): string {
  if (status === "healthy") return "var(--accent-green)";
  if (status === "configured") return "var(--accent-blue)";
  if (status === "unreachable" || status === "unavailable")
    return "var(--accent-red)";
  if (status === "stopped" || status === "disabled")
    return "var(--accent-yellow)";
  return "var(--text-muted)";
}

function SystemHealthPanel() {
  const { data, error, isLoading } = useSWR<DetailedHealth>(
    "detailed-health",
    getDetailedHealth,
    { refreshInterval: 15000 }
  );

  return (
    <div className="rounded-xl border border-[var(--border-color)] bg-[var(--bg-card)] p-6">
      <div className="flex items-center justify-between">
        <h3 className="text-sm font-semibold uppercase tracking-wider text-[var(--text-muted)]">
          System Health
        </h3>
        {data && (
          <span
            className="rounded-full px-3 py-1 text-xs font-bold"
            style={{
              background:
                data.status === "healthy"
                  ? "rgba(34,197,94,.15)"
                  : "rgba(234,179,8,.15)",
              color: dotColor(data.status === "healthy" ? "healthy" : "stopped"),
            }}
          >
            {data.status.toUpperCase()}
          </span>
        )}
      </div>

      {error && (
        <div className="mt-4 rounded-lg border border-[var(--accent-red)] bg-[var(--accent-red)]/10 px-4 py-3">
          <p className="text-sm font-medium text-[var(--accent-red)]">
            Cannot reach the backend
          </p>
          <p className="mt-1 text-xs text-[var(--text-secondary)]">
            {error instanceof ApiError ? error.message : String(error)}
          </p>
        </div>
      )}

      {isLoading && !data && (
        <p className="mt-4 text-sm text-[var(--text-muted)]">
          Checking components…
        </p>
      )}

      {data && (
        <div className="mt-4 grid gap-2">
          {Object.entries(data.components).map(([key, comp]) => (
            <div
              key={key}
              className="rounded-lg border border-[var(--border-color)] bg-[var(--bg-tertiary)] px-4 py-2"
            >
              <div className="flex items-center justify-between">
                <span className="text-sm text-[var(--text-secondary)]">
                  {HEALTH_LABELS[key] ?? key}
                </span>
                <div className="flex items-center gap-2">
                  <span
                    className="status-dot"
                    style={{ background: dotColor(comp.status) }}
                  />
                  <span className="text-xs text-[var(--text-muted)]">
                    {comp.status}
                    {comp.latency_ms != null && ` · ${comp.latency_ms}ms`}
                  </span>
                </div>
              </div>
              {comp.detail && (
                <p className="mt-1 text-xs text-[var(--text-muted)]">
                  {comp.detail}
                </p>
              )}
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
