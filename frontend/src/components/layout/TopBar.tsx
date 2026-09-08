"use client";

import { useState } from "react";
import useSWR from "swr";
import { LIVE_MS } from "@/lib/swr";
import {
  ApiError,
  TradingState,
  getTradingState,
  emergencyStop,
} from "@/lib/api";
import { modeColor, modeEmoji } from "@/lib/utils";

export function TopBar() {
  const { data: state, error, mutate } = useSWR<TradingState>(
    "trading-state",
    getTradingState,
    // Trading mode and emergency stop: the two things a user must never
    // see a stale value of. LIVE tier, like the trading page itself.
    { refreshInterval: LIVE_MS }
  );

  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<string | null>(null);

  const mode = state?.mode ?? "—";
  const offline = !!error;

  async function doStop() {
    setBusy(true);
    try {
      const r = await emergencyStop(false);
      await mutate();
      setConfirming(false);
      setResult(r.message);
      setTimeout(() => setResult(null), 6000);
    } catch (e) {
      setResult(e instanceof ApiError ? e.message : String(e));
      setTimeout(() => setResult(null), 8000);
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
      <header className="flex h-16 items-center justify-between border-b border-[var(--border-color)] bg-[var(--bg-secondary)] px-6">
        <div className="flex items-center gap-3">
          <div className="flex items-center gap-2 rounded-lg border border-[var(--border-color)] px-3 py-1.5">
            <span>{modeEmoji(mode)}</span>
            <span className={`text-sm font-semibold ${modeColor(mode)}`}>
              {offline ? "OFFLINE" : mode}
            </span>
          </div>

          {state?.emergency_stop && (
            <span className="rounded-lg bg-[var(--accent-red)]/15 px-3 py-1.5 text-xs font-bold text-[var(--accent-red)]">
              ⚠️ E-STOP ACTIVE
            </span>
          )}
          {state?.is_paused && !state.emergency_stop && (
            <span className="rounded-lg bg-[var(--accent-yellow)]/15 px-3 py-1.5 text-xs font-bold text-[var(--accent-yellow)]">
              ⏸ PAUSED
            </span>
          )}
          {offline && (
            <span className="rounded-lg bg-[var(--accent-red)]/15 px-3 py-1.5 text-xs font-medium text-[var(--accent-red)]">
              Backend unreachable
            </span>
          )}
        </div>

        <div className="flex items-center gap-4">
          <button
            onClick={() => setConfirming(true)}
            disabled={offline || busy || state?.emergency_stop}
            title={
              state?.emergency_stop
                ? "Emergency stop is already active"
                : offline
                ? "Backend unreachable"
                : "Immediately block all new trade entries"
            }
            className="rounded-lg border border-[var(--accent-red)] px-3 py-1.5 text-xs font-bold text-[var(--accent-red)] transition-colors hover:bg-[var(--accent-red)] hover:text-white disabled:cursor-not-allowed disabled:opacity-40 disabled:hover:bg-transparent disabled:hover:text-[var(--accent-red)]"
          >
            {busy ? "STOPPING…" : "⚠️ EMERGENCY STOP"}
          </button>

          <div
            className="flex items-center gap-2 rounded-lg border border-[var(--border-color)] px-3 py-1.5"
            title="Execution is disabled — no secure signer configured (§109)"
          >
            <span
              className="status-dot"
              style={{ background: "var(--text-muted)" }}
            />
            <span className="text-xs text-[var(--text-muted)]">
              No execution wallet
            </span>
          </div>
        </div>
      </header>

      {result && (
        <div className="border-b border-[var(--border-color)] bg-[var(--bg-tertiary)] px-6 py-2">
          <p className="text-xs text-[var(--text-secondary)]">{result}</p>
        </div>
      )}

      {confirming && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-4">
          <div className="w-full max-w-md rounded-xl border border-[var(--accent-red)] bg-[var(--bg-card)] p-6">
            <h3 className="text-lg font-bold text-[var(--accent-red)]">
              ⚠️ Emergency Stop
            </h3>
            <p className="mt-3 text-sm text-[var(--text-secondary)]">
              This immediately blocks all new trade entries and cancels pending
              intents. Current mode is <strong>{mode}</strong>.
            </p>
            <p className="mt-2 text-xs text-[var(--text-muted)]">
              Existing positions are <strong>not</strong> closed by this action.
              Closing requires a working execution path and is reported only
              after confirmation (§78).
            </p>
            <div className="mt-5 flex gap-3">
              <button
                onClick={() => setConfirming(false)}
                disabled={busy}
                className="flex-1 rounded-lg border border-[var(--border-color)] px-4 py-2 text-sm font-medium text-[var(--text-secondary)] disabled:opacity-50"
              >
                Cancel
              </button>
              <button
                onClick={doStop}
                disabled={busy}
                className="flex-1 rounded-lg border border-[var(--accent-red)] bg-[var(--accent-red)]/10 px-4 py-2 text-sm font-bold text-[var(--accent-red)] disabled:opacity-50"
              >
                {busy ? "Stopping…" : "Confirm Stop"}
              </button>
            </div>
          </div>
        </div>
      )}
    </>
  );
}
