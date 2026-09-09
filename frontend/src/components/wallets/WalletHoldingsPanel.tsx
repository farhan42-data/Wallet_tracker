"use client";

/**
 * What a tracked wallet holds, live.
 *
 * TWO SOURCES, SHOWN SEPARATELY, DELIBERATELY.
 *
 *   ON CHAIN     token accounts read from mainnet. What the wallet
 *                demonstrably owns right now. No entry price, no P&L —
 *                the chain does not record what you paid.
 *
 *   OUR BOOKS    open trades reconstructed from swaps we parsed. Has
 *                entry price and cost, but only sees swaps we could
 *                decode, so a transfer in or an unparsed venue is
 *                invisible to it.
 *
 * They are not merged. Merging them would need a rule for which one
 * wins, and every such rule is wrong somewhere in a way the reader
 * cannot see. Shown side by side, a disagreement is visible — and the
 * disagreement is the useful part: a position we call open that the
 * chain says is gone means an exit we failed to detect.
 */

import useSWR from "swr";
import { getWalletHoldings, WalletHoldings } from "@/lib/api";
import { LIVE_MS } from "@/lib/swr";
import { TokenIcon } from "@/components/tokens/TokenIcon";

function Num({
  value,
  suffix = "",
  digits = 4,
}: {
  value: number | null | undefined;
  suffix?: string;
  digits?: number;
}) {
  if (value == null) return <span className="text-[var(--text-muted)]">—</span>;
  return (
    <span>
      {value.toFixed(digits)}
      {suffix}
    </span>
  );
}

export function WalletHoldingsPanel({ walletId }: { walletId: string }) {
  const { data, error, isLoading } = useSWR<WalletHoldings>(
    ["wallet-holdings", walletId],
    () => getWalletHoldings(walletId),
    // Live: this is the panel a user opens to watch a wallet move.
    { refreshInterval: LIVE_MS }
  );

  if (error) {
    return (
      <p className="text-xs text-[var(--accent-red)]">
        Could not load holdings: {String(error)}
      </p>
    );
  }
  if (isLoading && !data) {
    return (
      <p className="text-xs text-[var(--text-muted)]">Reading the chain…</p>
    );
  }
  if (!data) return null;

  const chain = data.chain;

  return (
    <div className="space-y-4">
      {/* ── On-chain truth ─────────────────────────────────────── */}
      <div>
        <div className="flex flex-wrap items-baseline gap-x-4 gap-y-1">
          <h4 className="text-xs font-semibold uppercase tracking-wider text-[var(--text-secondary)]">
            On chain
          </h4>
          <span className="font-mono text-xs">
            <Num value={chain.sol_balance} suffix=" SOL" digits={6} />
          </span>
          <span className="text-xs text-[var(--text-muted)]">
            {chain.token_count == null
              ? "token count unknown"
              : `${chain.token_count} token${chain.token_count === 1 ? "" : "s"} held`}
          </span>
          {chain.fetched_at && (
            <span className="text-[11px] text-[var(--text-muted)]">
              read {new Date(chain.fetched_at).toLocaleTimeString()}
            </span>
          )}
        </div>

        {chain.error && (
          <p className="mt-1 text-[11px] text-[var(--accent-yellow)]">
            Chain read failed: {chain.error}. Values are unknown, not zero.
          </p>
        )}

        {chain.tokens.length > 0 && (
          <div className="mt-2 flex flex-wrap gap-1.5">
            {chain.tokens.slice(0, 12).map((t) => (
              <button
                key={t.mint}
                type="button"
                onClick={() => navigator.clipboard?.writeText(t.mint)}
                title={`${t.mint} — click to copy`}
                className="inline-flex items-center gap-1.5 rounded bg-[var(--bg-card)] px-2 py-1 font-mono text-[11px] hover:text-[var(--accent-blue)]"
              >
                {/* Icon and symbol are both LABELS; the mint is the
                    identity. A token can display any image and any name,
                    including a real project's, so the address stays on
                    the tooltip and the copy action, always. */}
                <TokenIcon src={t.icon} symbol={t.symbol} />
                {t.symbol ?? `${t.mint.slice(0, 6)}…${t.mint.slice(-4)}`}{" "}
                <span className="text-[var(--text-muted)]">
                  {t.amount.toLocaleString(undefined, {
                    maximumFractionDigits: 4,
                  })}
                </span>
              </button>
            ))}
            {chain.tokens.length > 12 && (
              <span className="self-center text-[11px] text-[var(--text-muted)]">
                +{chain.tokens.length - 12} more
              </span>
            )}
          </div>
        )}
      </div>

      {/* ── Reconstructed open positions ───────────────────────── */}
      <div>
        <h4 className="text-xs font-semibold uppercase tracking-wider text-[var(--text-secondary)]">
          Open positions (our reconstruction) · {data.open_count}
        </h4>
        {data.open_positions.length === 0 ? (
          <p className="mt-1 text-xs text-[var(--text-muted)]">
            No open positions reconstructed from this wallet&apos;s history.
          </p>
        ) : (
          <div className="mt-2 overflow-x-auto">
            <table className="w-full text-xs">
              <thead>
                <tr className="text-left text-[11px] uppercase text-[var(--text-muted)]">
                  <th className="py-1 pr-3">Token</th>
                  <th className="py-1 pr-3">Entry</th>
                  <th className="py-1 pr-3">Staked</th>
                  <th className="py-1 pr-3">Since</th>
                  <th className="py-1">Chain agrees?</th>
                </tr>
              </thead>
              <tbody>
                {data.open_positions.slice(0, 10).map((p) => (
                  <tr
                    key={p.token_address}
                    className="border-t border-[var(--border-color)]/40"
                  >
                    <td className="py-1 pr-3 font-mono">
                      <span className="inline-flex items-center gap-1.5">
                        <TokenIcon
                          src={p.token_icon}
                          symbol={p.token_symbol}
                        />
                        <span title={p.token_address}>
                          {p.token_symbol ??
                            `${p.token_address.slice(0, 8)}…`}
                        </span>
                      </span>
                    </td>
                    <td className="py-1 pr-3 font-mono">
                      <Num value={p.entry_price_sol} digits={9} />
                    </td>
                    <td className="py-1 pr-3 font-mono">
                      <Num value={p.entry_value_sol} suffix=" SOL" />
                    </td>
                    <td className="py-1 pr-3 text-[var(--text-muted)]">
                      {p.entry_time
                        ? new Date(p.entry_time).toLocaleDateString()
                        : "—"}
                    </td>
                    <td className="py-1">
                      {/* The disagreement this panel exists to expose. */}
                      {p.still_held_on_chain == null ? (
                        <span className="text-[var(--text-muted)]">
                          unknown
                        </span>
                      ) : p.still_held_on_chain ? (
                        <span className="text-[var(--accent-green)]">
                          still held
                        </span>
                      ) : (
                        <span
                          className="text-[var(--accent-yellow)]"
                          title="We record this position as open, but the wallet no longer holds the token — its exit was not detected."
                        >
                          sold — exit missed
                        </span>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>

      {/* ── Closed history ─────────────────────────────────────── */}
      <div>
        <h4 className="text-xs font-semibold uppercase tracking-wider text-[var(--text-secondary)]">
          Recent closed trades · {data.closed_total} total
        </h4>
        {data.recent_closed.length === 0 ? (
          <p className="mt-1 text-xs text-[var(--text-muted)]">
            No closed trades reconstructed yet.
          </p>
        ) : (
          <div className="mt-2 flex flex-wrap gap-1.5">
            {data.recent_closed.slice(0, 8).map((t, i) => (
              <span
                key={`${t.token_address}-${i}`}
                className="inline-flex items-center gap-1.5 rounded bg-[var(--bg-card)] px-2 py-1 font-mono text-[11px]"
                title={t.token_address}
              >
                <TokenIcon src={t.token_icon} symbol={t.token_symbol} />
                {t.token_symbol ?? `${t.token_address.slice(0, 6)}…`}{" "}
                <span
                  className={
                    (t.realized_pnl_sol ?? 0) >= 0
                      ? "text-[var(--accent-green)]"
                      : "text-[var(--accent-red)]"
                  }
                >
                  {t.realized_pnl_sol == null
                    ? "—"
                    : `${t.realized_pnl_sol >= 0 ? "+" : ""}${t.realized_pnl_sol.toFixed(4)}`}
                </span>
              </span>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}
