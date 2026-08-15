"use client";

import { useState } from "react";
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
import { cn, shortenAddress, formatPct, pnlColor, formatSOL } from "@/lib/utils";

/** Base58 alphabet — Solana addresses exclude 0, O, I, l. */
const BASE58 = /^[1-9A-HJ-NP-Za-km-z]+$/;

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
      const wallet = await addTrackedWallet(address.trim(), label.trim() || undefined);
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
    getTrackedWallets,
    { refreshInterval: 15000 }
  );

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

      {/* Ingestion is not available without a blockchain data provider */}
      <div className="rounded-lg border border-[var(--accent-yellow)]/40 bg-[var(--accent-yellow)]/5 px-4 py-3">
        <p className="text-xs font-medium text-[var(--accent-yellow)]">
          Historical ingestion is not running
        </p>
        <p className="mt-1 text-xs text-[var(--text-muted)]">
          Wallets are stored and persist across restarts, but skill scores and
          trade history stay empty until <code>HELIUS_API_KEY</code> is set and
          the ingestion worker runs. Empty metrics below are real, not
          placeholders.
        </p>
      </div>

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
        <div className="overflow-x-auto rounded-xl border border-[var(--border-color)] bg-[var(--bg-card)]">
          <table className="w-full text-sm">
            <thead>
              <tr className="border-b border-[var(--border-color)] text-left text-xs uppercase tracking-wider text-[var(--text-muted)]">
                <th className="px-4 py-3">Wallet</th>
                <th className="px-4 py-3">Skill</th>
                <th className="px-4 py-3">P&L</th>
                <th className="px-4 py-3">Win Rate</th>
                <th className="px-4 py-3">Txs</th>
                <th className="px-4 py-3">Status</th>
                <th className="px-4 py-3 text-right">Actions</th>
              </tr>
            </thead>
            <tbody>
              {wallets.map((w) => (
                <tr
                  key={w.id}
                  className="border-b border-[var(--border-color)]/50 last:border-0"
                >
                  <td className="px-4 py-3">
                    <div className="font-mono text-xs text-[var(--text-primary)]">
                      {shortenAddress(w.address)}
                    </div>
                    {w.label && (
                      <div className="text-xs text-[var(--text-muted)]">
                        {w.label}
                      </div>
                    )}
                  </td>
                  <td className="px-4 py-3">
                    {w.skill_score != null ? (
                      `${w.skill_score.toFixed(0)}/100`
                    ) : (
                      <span className="text-xs text-[var(--text-muted)]">
                        not analyzed
                      </span>
                    )}
                  </td>
                  <td
                    className={cn("px-4 py-3", pnlColor(w.total_pnl_sol ?? 0))}
                  >
                    {w.total_pnl_sol != null ? formatSOL(w.total_pnl_sol) : "—"}
                  </td>
                  <td className="px-4 py-3">
                    {w.win_rate != null ? formatPct(w.win_rate) : "—"}
                  </td>
                  <td className="px-4 py-3">{w.total_transactions}</td>
                  <td className="px-4 py-3">
                    <span
                      className={cn(
                        "rounded-full px-2 py-1 text-xs font-medium",
                        statusStyle(w.status)
                      )}
                    >
                      {w.status}
                    </span>
                  </td>
                  <td className="px-4 py-3">
                    <div className="flex justify-end gap-2">
                      <button
                        onClick={() =>
                          act(
                            w.id,
                            () => triggerIngestion(w.id),
                            "Ingestion requested — worker not running yet."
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
                              `Remove ${shortenAddress(w.address)} from tracking?`
                            )
                          ) {
                            act(w.id, () => removeWallet(w.id), "Wallet removed");
                          }
                        }}
                        disabled={busyId === w.id}
                        className="rounded border border-[var(--border-color)] px-2 py-1 text-xs text-[var(--accent-red)] hover:border-[var(--accent-red)] disabled:opacity-40"
                      >
                        Remove
                      </button>
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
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
