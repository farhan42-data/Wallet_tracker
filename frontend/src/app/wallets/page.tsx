"use client";

import { Fragment, useState } from "react";
import useSWR from "swr";
import {
  ApiError,
  TrackedWallet,
  getTrackedWallets,
  addTrackedWallet,
  updateWalletStatus,
  removeWallet,
  triggerIngestion,
} from "@/lib/api";
import { getResearchPopulation } from "@/lib/api";
import { cn, shortenAddress, formatPct, pnlColor, formatSOL } from "@/lib/utils";
import { LIVE_MS, SLOW_MS } from "@/lib/swr";
import { WalletHoldingsPanel } from "@/components/wallets/WalletHoldingsPanel";

/** Base58 alphabet — Solana addresses exclude 0, O, I, l. */
const BASE58 = /^[1-9A-HJ-NP-Za-km-z]+$/;

/** Colour for a state value. Unknown/insufficient is never green. */
const STATE_STYLE: Record<string, string> = {
  ACTIVE: "bg-emerald-500/15 text-emerald-300",
  REMOVED: "bg-[var(--bg-tertiary)] text-[var(--text-muted)]",
  COMPLETED: "bg-emerald-500/15 text-emerald-300",
  RUNNING: "bg-blue-500/15 text-blue-300",
  QUEUED: "bg-blue-500/15 text-blue-300",
  // Durable ingestion job states (P0-7). COMPLETED already exists
  // above and stays green; the rest must never read as healthy.
  PENDING: "bg-blue-500/15 text-blue-300",
  PROCESSING: "bg-blue-500/15 text-blue-300",
  RETRYABLE: "bg-amber-500/15 text-amber-300",
  POISONED: "bg-red-500/15 text-red-300",
  CANCELLED: "bg-[var(--bg-tertiary)] text-[var(--text-muted)]",
  NOT_CONFIGURED: "bg-amber-500/15 text-amber-300",
  PARTIAL: "bg-amber-500/15 text-amber-300",
  FAILED: "bg-red-500/15 text-red-300",
  NEVER_RUN: "bg-[var(--bg-tertiary)] text-[var(--text-muted)]",
  QUALIFIED: "bg-emerald-500/15 text-emerald-300",
  INSUFFICIENT_HISTORY: "bg-amber-500/15 text-amber-300",
  NOT_ANALYSED: "bg-[var(--bg-tertiary)] text-[var(--text-muted)]",
  CONNECTED: "bg-emerald-500/15 text-emerald-300",
  REQUESTED_NOT_CONFIRMED: "bg-amber-500/15 text-amber-300",
  LISTENER_UNAVAILABLE: "bg-red-500/15 text-red-300",
  NOT_MONITORED: "bg-[var(--bg-tertiary)] text-[var(--text-muted)]",
  TIER_A: "bg-emerald-500/15 text-emerald-300",
  TIER_B: "bg-emerald-500/10 text-emerald-400/80",
  TIER_C: "bg-amber-500/15 text-amber-300",
  TIER_D: "bg-[var(--bg-tertiary)] text-[var(--text-muted)]",
  UNKNOWN: "bg-[var(--bg-tertiary)] text-[var(--text-muted)]",
};

const STATE_HELP: Record<string, string> = {
  REQUESTED_NOT_CONFIRMED:
    "The database says MONITORING but the listener holds no subscription for this address.",
  PARTIAL: "Transactions exist but ingestion never reported completion.",
  NEVER_RUN: "Historical ingestion has not been run for this wallet.",
  PENDING: "Ingestion is durably queued and waiting for a worker.",
  PROCESSING: "A worker holds this ingestion job and is running it.",
  RETRYABLE: "Ingestion failed transiently and is scheduled to retry.",
  POISONED: "Ingestion failed repeatedly and stopped. Operator action needed.",
  CANCELLED: "Ingestion was cancelled, usually because the wallet was removed.",
  NOT_CONFIGURED: "No blockchain data provider is configured, so ingestion cannot run.",
  INSUFFICIENT_HISTORY:
    "Fewer than 15 settled trades — too little history to score.",
  NOT_ANALYSED: "Wallet intelligence has not been computed.",
  TIER_A: "50+ settled trades. Describes evidence volume, not profitability.",
  TIER_B: "30-49 settled trades.",
  TIER_C: "15-29 settled trades.",
  TIER_D: "Fewer than 15 settled trades.",
  UNKNOWN: "Not measured — this is not the same as zero.",
};

function StateChip({ value }: { value: string }) {
  return (
    <span
      title={STATE_HELP[value] ?? undefined}
      className={cn(
        "rounded px-1.5 py-0.5 text-[10px] font-medium",
        STATE_STYLE[value] ?? "bg-[var(--bg-tertiary)] text-[var(--text-muted)]"
      )}
    >
      {value}
    </span>
  );
}

function validateSolanaAddress(addr: string): string | null {
  const a = addr.trim();
  if (!a) return "Enter a wallet address.";
  if (a.length < 32 || a.length > 44)
    return `Solana addresses are 32–44 characters (got ${a.length}).`;
  if (!BASE58.test(a))
    return "Contains characters that are not valid base58 (no 0, O, I, or l).";
  return null;
}

function AddWalletModal({
  isOpen,
  onClose,
  onAdded,
}: {
  isOpen: boolean;
  onClose: () => void;
  onAdded: (w: TrackedWallet) => void;
}) {
  const [address, setAddress] = useState("");
  const [label, setLabel] = useState("");
  // WHEN monitoring starts, not WHETHER. Either way the backend ends up
  // watching this wallet: added without it, the wallet is INGESTING
  // until the historical backfill completes and is then promoted to
  // MONITORING automatically. This only decides whether the listener
  // subscribes now or after that finishes.
  const [monitorImmediately, setMonitorImmediately] = useState(false);
  const [error, setError] = useState("");
  const [submitting, setSubmitting] = useState(false);

  if (!isOpen) return null;

  const handleSubmit = async () => {
    const validationError = validateSolanaAddress(address);
    if (validationError) {
      setError(validationError);
      return;
    }

    setSubmitting(true);
    setError("");
    try {
      const wallet = await addTrackedWallet(
        address.trim(),
        label.trim() || undefined,
        monitorImmediately
      );
      onAdded(wallet);
      setAddress("");
      setLabel("");
      onClose();
    } catch (e) {
      setError(e instanceof ApiError ? e.message : String(e));
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4">
      <div className="w-full max-w-md rounded-xl border border-[var(--border-color)] bg-[var(--bg-secondary)] p-6">
        <h3 className="text-lg font-bold text-[var(--text-primary)]">
          Add Tracked Wallet
        </h3>
        <p className="mt-1 text-sm text-[var(--text-muted)]">
          Enter a public Solana wallet address to analyze and monitor.
        </p>

        <div className="mt-4 space-y-3">
          <div>
            <label className="text-xs font-medium text-[var(--text-secondary)]">
              Wallet Address
            </label>
            <input
              type="text"
              value={address}
              onChange={(e) => setAddress(e.target.value)}
              onKeyDown={(e) => e.key === "Enter" && handleSubmit()}
              placeholder="e.g. 5Q544fKrFoe6tsEbD7S8EmxGTJYAKtTVhAW5Q5pge4j1"
              disabled={submitting}
              className="mt-1 w-full rounded-lg border border-[var(--border-color)] bg-[var(--bg-primary)] px-3 py-2 font-mono text-xs text-[var(--text-primary)] placeholder-[var(--text-muted)] focus:border-[var(--accent-blue)] focus:outline-none disabled:opacity-50"
            />
          </div>
          <div>
            <label className="text-xs font-medium text-[var(--text-secondary)]">
              Label (optional)
            </label>
            <input
              type="text"
              value={label}
              onChange={(e) => setLabel(e.target.value)}
              onKeyDown={(e) => e.key === "Enter" && handleSubmit()}
              placeholder="e.g. Smart Money Alpha"
              disabled={submitting}
              className="mt-1 w-full rounded-lg border border-[var(--border-color)] bg-[var(--bg-primary)] px-3 py-2 text-sm text-[var(--text-primary)] placeholder-[var(--text-muted)] focus:border-[var(--accent-blue)] focus:outline-none disabled:opacity-50"
            />
          </div>
          {/* The choice the user asked for, stated in terms of what
              actually differs. Neither option skips ingestion and
              neither leaves the wallet unwatched. */}
          <fieldset className="rounded-lg border border-[var(--border-color)] p-3">
            <legend className="px-1 text-xs font-medium text-[var(--text-secondary)]">
              When should we start watching for new trades?
            </legend>
            <label className="flex cursor-pointer items-start gap-2 py-1">
              <input
                type="radio"
                name="monitor-start"
                checked={!monitorImmediately}
                onChange={() => setMonitorImmediately(false)}
                disabled={submitting}
                className="mt-0.5"
              />
              <span className="text-xs">
                <span className="font-medium text-[var(--text-primary)]">
                  After the history loads
                </span>
                <span className="block text-[var(--text-muted)]">
                  Backfill and score the wallet first, then start
                  monitoring automatically. Its first trades can be
                  copied straight away, but any trade during the
                  backfill is missed.
                </span>
              </span>
            </label>
            <label className="flex cursor-pointer items-start gap-2 py-1">
              <input
                type="radio"
                name="monitor-start"
                checked={monitorImmediately}
                onChange={() => setMonitorImmediately(true)}
                disabled={submitting}
                className="mt-0.5"
              />
              <span className="text-xs">
                <span className="font-medium text-[var(--text-primary)]">
                  Immediately
                </span>
                <span className="block text-[var(--text-muted)]">
                  Subscribe now, load history in parallel. Nothing is
                  missed, but until the history is scored the engine
                  records early trades as WATCH rather than copying
                  them.
                </span>
              </span>
            </label>
          </fieldset>

          {error && (
            <div className="rounded-lg border border-[var(--accent-red)] bg-[var(--accent-red)]/10 px-3 py-2">
              <p className="text-xs text-[var(--accent-red)]">{error}</p>
            </div>
          )}
        </div>

        <div className="mt-6 flex justify-end gap-3">
          <button
            onClick={onClose}
            disabled={submitting}
            className="rounded-lg border border-[var(--border-color)] px-4 py-2 text-sm text-[var(--text-secondary)] hover:bg-[var(--bg-tertiary)] disabled:opacity-50"
          >
            Cancel
          </button>
          <button
            onClick={handleSubmit}
            disabled={submitting}
            className="rounded-lg bg-[var(--accent-blue)] px-4 py-2 text-sm font-medium text-white hover:opacity-90 disabled:opacity-50"
          >
            {submitting ? "Adding…" : "Add Wallet"}
          </button>
        </div>
      </div>
    </div>
  );
}

function statusStyle(status: string) {
  switch (status) {
    case "MONITORING":
      return "bg-[var(--accent-green)]/15 text-[var(--accent-green)]";
    case "INGESTING":
      return "bg-[var(--accent-blue)]/15 text-[var(--accent-blue)]";
    case "PAPER":
      return "bg-[var(--accent-yellow)]/15 text-[var(--accent-yellow)]";
    case "LIVE":
      return "bg-[var(--accent-red)]/15 text-[var(--accent-red)]";
    case "ERROR":
      return "bg-[var(--accent-red)]/15 text-[var(--accent-red)]";
    default:
      return "bg-[var(--text-muted)]/15 text-[var(--text-muted)]";
  }
}

export default function WalletsPage() {
  const { data, error, isLoading, mutate } = useSWR(
    "tracked-wallets",
    () => getTrackedWallets(),
    { refreshInterval: LIVE_MS }
  );
  const counts = data?.counts;
  // Research eligibility comes from the one authoritative service, so this
  // page cannot disagree with what an experiment would actually include.
  const { data: population } = useSWR(
    "research-population",
    getResearchPopulation,
    { refreshInterval: SLOW_MS }
  );
  const eligibilityByAddress = new Map(
    (population?.wallets ?? []).map((d) => [d.wallet_address, d])
  );

  // Which wallet's holdings panel is open. One at a time: each open
  // panel is a live poll against the chain, so expanding several would
  // multiply RPC calls for rows nobody is reading.
  const [expandedId, setExpandedId] = useState<string | null>(null);
  const [showAddModal, setShowAddModal] = useState(false);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [toast, setToast] = useState<{ kind: "ok" | "err"; msg: string } | null>(
    null
  );

  function notify(kind: "ok" | "err", msg: string) {
    setToast({ kind, msg });
    setTimeout(() => setToast(null), 6000);
  }

  async function act(id: string, fn: () => Promise<unknown>, okMsg: string) {
    setBusyId(id);
    try {
      await fn();
      await mutate();
      notify("ok", okMsg);
    } catch (e) {
      notify("err", e instanceof ApiError ? e.message : String(e));
    } finally {
      setBusyId(null);
    }
  }

  const wallets = data?.wallets ?? [];

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <h2 className="text-xl font-bold text-[var(--text-primary)]">
            Tracked Wallets
          </h2>
          <p className="text-sm text-[var(--text-muted)]">
            {data ? `${data.total} wallet(s) tracked` : "Loading…"}
          </p>
        </div>
        <button
          onClick={() => setShowAddModal(true)}
          className="rounded-lg bg-[var(--accent-blue)] px-4 py-2 text-sm font-medium text-white hover:opacity-90"
        >
          + Add Wallet
        </button>
      </div>

      {toast && (
        <div
          className={cn(
            "rounded-lg border px-4 py-3 text-sm",
            toast.kind === "ok"
              ? "border-[var(--accent-green)] bg-[var(--accent-green)]/10 text-[var(--accent-green)]"
              : "border-[var(--accent-red)] bg-[var(--accent-red)]/10 text-[var(--accent-red)]"
          )}
        >
          {toast.msg}
        </div>
      )}

      {error && (
        <div className="rounded-xl border border-[var(--accent-red)] bg-[var(--accent-red)]/5 p-6">
          <h3 className="font-bold text-[var(--accent-red)]">
            Cannot load wallets
          </h3>
          <p className="mt-2 text-sm text-[var(--text-secondary)]">
            {error instanceof ApiError ? error.message : String(error)}
          </p>
        </div>
      )}

      {/*
        Ingestion state is reported per wallet in the table rather than as
        a blanket banner. A fixed "not running" message asserted a global
        state that was simply false once ingestion had completed.
      */}
      {counts && counts.non_evidence_wallets > 0 && (
        <div className="rounded-lg border border-[var(--accent-yellow)]/40 bg-[var(--accent-yellow)]/5 px-4 py-3">
          <p className="text-xs font-medium text-[var(--accent-yellow)]">
            {counts.non_evidence_wallets} wallet(s) are not real Solana
            addresses
          </p>
          <p className="mt-1 text-xs text-[var(--text-muted)]">
            They are excluded from every research and analytics population.
            Removing them from tracking keeps their rows; deleting their data
            is a separate, irreversible action.
          </p>
        </div>
      )}

      {isLoading && !data ? (
        <div className="rounded-xl border border-[var(--border-color)] bg-[var(--bg-card)] p-12 text-center">
          <p className="text-sm text-[var(--text-muted)]">Loading wallets…</p>
        </div>
      ) : wallets.length === 0 && !error ? (
        <div className="rounded-xl border border-[var(--border-color)] bg-[var(--bg-card)] p-12 text-center">
          <p className="text-sm text-[var(--text-muted)]">
            No wallets tracked yet.
          </p>
          <button
            onClick={() => setShowAddModal(true)}
            className="mt-4 rounded-lg bg-[var(--accent-blue)] px-4 py-2 text-sm font-medium text-white hover:opacity-90"
          >
            + Add your first wallet
          </button>
        </div>
      ) : (
        <>
        {counts && (
          <div className="mb-4 flex flex-wrap items-center gap-4 rounded-xl border border-[var(--border-color)] bg-[var(--bg-card)] px-4 py-3 text-xs">
            <span className="text-[var(--text-secondary)]">
              <span className="font-semibold text-[var(--text-primary)]">
                {counts.real_wallets}
              </span>{" "}
              real
            </span>
            <span className="text-[var(--text-secondary)]">
              <span className="font-semibold text-[var(--text-primary)]">
                {counts.qualified_wallets}
              </span>{" "}
              qualified (Tier A/B)
            </span>
            {counts.non_evidence_wallets > 0 && (
              <span className="text-amber-300">
                {counts.non_evidence_wallets} not evidence
              </span>
            )}
            <span className="flex gap-2">
              {Object.entries(counts.tiers).map(([tier, n]) => (
                <span key={tier} className="flex items-center gap-1">
                  <StateChip value={tier} />
                  <span className="text-[var(--text-muted)]">{n}</span>
                </span>
              ))}
            </span>
            {population?.summary && (
              <span className="text-[var(--text-secondary)]">
                <span className="font-semibold text-[var(--text-primary)]">
                  {population.summary.eligible}
                </span>{" "}
                research-eligible ·{" "}
                {population.summary.total_settled_trades} settled trades
              </span>
            )}
            <span className="ml-auto text-[var(--text-muted)]">
              Metrics below describe the SOURCE wallet, not our paper or
              backtest performance.
            </span>
          </div>
        )}
        <div className="overflow-x-auto rounded-xl border border-[var(--border-color)] bg-[var(--bg-card)]">
          <table className="w-full text-sm">
            <thead>
              <tr className="border-b border-[var(--border-color)] text-left text-xs uppercase tracking-wider text-[var(--text-muted)]">
                <th className="px-4 py-3">Wallet</th>
                <th className="px-4 py-3">Source Skill</th>
                <th className="px-4 py-3">Source P&amp;L</th>
                <th className="px-4 py-3">Source Win Rate</th>
                <th className="px-4 py-3">Txs</th>
                <th className="px-4 py-3">Tracking</th>
                <th className="px-4 py-3">Ingestion</th>
                <th className="px-4 py-3">Analysis</th>
                <th className="px-4 py-3">Monitoring</th>
                <th className="px-4 py-3">Tier</th>
                <th className="px-4 py-3">Research</th>
                <th className="px-4 py-3 text-right">Actions</th>
              </tr>
            </thead>
            <tbody>
              {wallets.map((w) => (
                <Fragment key={w.id}>
                <tr
                  className="border-b border-[var(--border-color)]/50 last:border-0"
                >
                  <td className="px-4 py-3">
                    <button
                      type="button"
                      onClick={() =>
                        setExpandedId(expandedId === w.id ? null : w.id)
                      }
                      className="text-left font-mono text-xs text-[var(--text-primary)] hover:text-[var(--accent-blue)]"
                      title="Show what this wallet holds right now"
                    >
                      {expandedId === w.id ? "▾ " : "▸ "}
                      {shortenAddress(w.address)}
                    </button>
                    {w.label && (
                      <div className="text-xs text-[var(--text-muted)]">
                        {w.label}
                      </div>
                    )}
                    {!w.states.counts_as_evidence && (
                      <div
                        className="mt-1 inline-block rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] text-amber-300"
                        title="Not a real Solana public key. Excluded from all research and analytics."
                      >
                        {w.states.provenance} — not evidence
                      </div>
                    )}
                  </td>
                  <td className="px-4 py-3">
                    {w.source_skill_score != null &&
                    w.states.analysis === "QUALIFIED" ? (
                      `${w.source_skill_score.toFixed(0)}/100`
                    ) : (
                      <span className="text-xs text-[var(--text-muted)]">
                        {w.states.analysis === "INSUFFICIENT_HISTORY"
                          ? "INSUFFICIENT_HISTORY"
                          : "NOT_ANALYSED"}
                      </span>
                    )}
                  </td>
                  <td
                    className={cn(
                      "px-4 py-3",
                      w.source_pnl_sol != null ? pnlColor(w.source_pnl_sol) : ""
                    )}
                  >
                    {w.source_pnl_sol != null ? (
                      formatSOL(w.source_pnl_sol)
                    ) : (
                      <span className="text-xs text-[var(--text-muted)]">
                        UNKNOWN
                      </span>
                    )}
                  </td>
                  <td className="px-4 py-3">
                    {w.source_win_rate != null ? (
                      formatPct(w.source_win_rate)
                    ) : (
                      <span className="text-xs text-[var(--text-muted)]">
                        UNKNOWN
                      </span>
                    )}
                  </td>
                  <td className="px-4 py-3">{w.total_transactions}</td>
                  <td className="px-4 py-3">
                    <StateChip value={w.states.tracking} />
                  </td>
                  <td className="px-4 py-3">
                    <StateChip value={w.states.ingestion} />
                    {w.states.last_error && (
                      <div
                        className="mt-1 max-w-[12rem] truncate text-[10px] text-[var(--accent-red)]"
                        title={w.states.last_error}
                      >
                        {w.states.last_error}
                      </div>
                    )}
                  </td>
                  <td className="px-4 py-3">
                    <StateChip value={w.states.analysis} />
                  </td>
                  <td className="px-4 py-3">
                    <StateChip value={w.states.monitoring} />
                  </td>
                  <td className="px-4 py-3">
                    <StateChip value={w.states.data_quality} />
                    {w.states.settled_trades != null && (
                      <div className="mt-1 text-[10px] text-[var(--text-muted)]">
                        {w.states.settled_trades} settled
                      </div>
                    )}
                  </td>
                  <td className="px-4 py-3">
                    {(() => {
                      const e = eligibilityByAddress.get(w.address);
                      if (!e)
                        return (
                          <span className="text-[10px] text-[var(--text-muted)]">
                            UNKNOWN
                          </span>
                        );
                      return (
                        <div>
                          <span
                            className={cn(
                              "rounded px-1.5 py-0.5 text-[10px] font-medium",
                              e.eligible
                                ? "bg-emerald-500/15 text-emerald-300"
                                : "bg-amber-500/15 text-amber-300"
                            )}
                            title={
                              e.eligible
                                ? "Every eligibility check passed."
                                : e.reasons.join(", ")
                            }
                          >
                            {e.eligible ? "ELIGIBLE" : "EXCLUDED"}
                          </span>
                          {!e.eligible && (
                            <div className="mt-1 max-w-[14rem] text-[10px] text-[var(--text-muted)]">
                              {e.reason}
                            </div>
                          )}
                        </div>
                      );
                    })()}
                  </td>
                  <td className="px-4 py-3">
                    <div className="flex justify-end gap-2">
                      <button
                        onClick={() =>
                          act(
                            w.id,
                            () => triggerIngestion(w.id),
                            "Ingestion requested. A durable job was queued; the worker picks it up."
                          )
                        }
                        disabled={busyId === w.id}
                        className="rounded border border-[var(--border-color)] px-2 py-1 text-xs text-[var(--text-secondary)] hover:border-[var(--accent-blue)] disabled:opacity-40"
                      >
                        Ingest
                      </button>
                      <button
                        onClick={() =>
                          act(
                            w.id,
                            () =>
                              updateWalletStatus(
                                w.id,
                                w.status === "MONITORING"
                                  ? "DISABLED"
                                  : "MONITORING"
                              ),
                            "Status updated"
                          )
                        }
                        disabled={busyId === w.id}
                        className="rounded border border-[var(--border-color)] px-2 py-1 text-xs text-[var(--text-secondary)] hover:border-[var(--accent-yellow)] disabled:opacity-40"
                      >
                        {w.status === "MONITORING" ? "Pause" : "Monitor"}
                      </button>
                      <button
                        onClick={() => {
                          if (
                            confirm(
                              `Stop tracking ${shortenAddress(w.address)}?\n\n` +
                                `Its ${w.states.settled_trades ?? 0} settled ` +
                                `trade(s) are KEPT for research. This is ` +
                                `reversible — re-adding the wallet restores it.`
                            )
                          ) {
                            act(
                              w.id,
                              () => removeWallet(w.id, false),
                              "Removed from tracking; history kept."
                            );
                          }
                        }}
                        disabled={busyId === w.id}
                        className="rounded border border-[var(--border-color)] px-2 py-1 text-xs text-[var(--accent-yellow)] hover:border-[var(--accent-yellow)] disabled:opacity-40"
                        title="Stop watching this wallet. Historical trades and research data are retained."
                      >
                        Untrack
                      </button>
                      <button
                        onClick={() => {
                          if (
                            confirm(
                              `PERMANENTLY DELETE ${shortenAddress(w.address)}?\n\n` +
                                `This erases the wallet and every record ` +
                                `referencing it, including ` +
                                `${w.states.settled_trades ?? 0} settled trade(s) ` +
                                `used by research.\n\nThis CANNOT be undone.`
                            )
                          ) {
                            act(
                              w.id,
                              () => removeWallet(w.id, true),
                              "Wallet and all its data deleted."
                            );
                          }
                        }}
                        disabled={busyId === w.id}
                        className="rounded border border-[var(--accent-red)]/40 px-2 py-1 text-xs text-[var(--accent-red)] hover:bg-[var(--accent-red)]/10 disabled:opacity-40"
                        title="Irreversibly delete the wallet and all of its data, including research history."
                      >
                        Delete data
                      </button>
                    </div>
                  </td>
                </tr>
                {expandedId === w.id && (
                  <tr className="border-b border-[var(--border-color)]/50">
                    <td colSpan={12} className="bg-[var(--bg-tertiary)]/30 px-4 py-4">
                      <WalletHoldingsPanel walletId={w.id} />
                    </td>
                  </tr>
                )}
                </Fragment>
              ))}
            </tbody>
          </table>
        </div>
        </>
      )}

      <AddWalletModal
        isOpen={showAddModal}
        onClose={() => setShowAddModal(false)}
        onAdded={(w) => {
          mutate();
          notify("ok", `Added ${shortenAddress(w.address)} — status ${w.status}`);
        }}
      />
    </div>
  );
}
