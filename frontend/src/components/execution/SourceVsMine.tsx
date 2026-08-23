"use client";

/**
 * Source wallet vs my wallet, for one detected event.
 *
 * THE QUESTION THIS ANSWERS
 *
 * "They bought this — what did I do about it, and why?"
 *
 * The activity feed already carried every piece of that answer (source
 * trade, decision, sizing ladder, risk verdict, fill, position), but as
 * a flat row where the source's numbers and mine sat in the same visual
 * space. Two columns is not decoration here: the product's whole claim
 * is that it does NOT blindly mirror, so the difference between what the
 * source staked and what I staked is the thing being displayed.
 *
 * THREE RULES THIS COMPONENT FOLLOWS
 *
 * 1. A skip is an outcome, not an absence. "Not copied" always shows the
 *    reason — the binding sizing constraint, the risk veto, or the
 *    strategy's own refusal — because "why didn't it trade?" is the
 *    question the system exists to answer.
 * 2. Real and simulated fills are never rendered in the same slot.
 * 3. null renders as "—", never as 0. An unpriceable position is not a
 *    worthless one.
 */

import { ActivityEvent } from "@/lib/api";

function num(v: number | null | undefined, dp = 4): string {
  if (v === null || v === undefined || Number.isNaN(v)) return "—";
  return v.toFixed(dp);
}

function signed(v: number | null | undefined, dp = 4): string {
  if (v === null || v === undefined || Number.isNaN(v)) return "—";
  return `${v > 0 ? "+" : ""}${v.toFixed(dp)}`;
}

function pnlColor(v: number | null | undefined): string {
  if (v === null || v === undefined) return "var(--text-muted)";
  if (v > 0) return "var(--accent-green)";
  if (v < 0) return "var(--accent-red)";
  return "var(--text-secondary)";
}

function short(v: string | null | undefined, n = 8): string {
  if (!v) return "—";
  return `${v.slice(0, n)}…`;
}

/**
 * Why this event did not become a trade.
 *
 * Ordered by specificity: the sizing engine's binding constraint says
 * more than "risk rejected", which says more than the raw outcome. A
 * generic "SKIP" teaches the user nothing.
 */
function refusalReason(e: ActivityEvent): string {
  if (e.sizing?.binding_constraint && e.decision === "SKIP") {
    const cap = e.sizing.binding_constraint;
    const readable: Record<string, string> = {
      NO_CAPITAL_AVAILABLE: "no spendable capital after the fee reserve",
      BELOW_MIN_VIABLE_NOTIONAL: "position too small to be economic",
      FIXED_COSTS_DOMINATE: "fees would dominate a position this size",
      RISK_LIMIT_EXHAUSTED: "a risk limit left no headroom",
      NO_CONVICTION: "the strategy did not ask for exposure",
      CASH_AFTER_RESERVE: "limited by available cash",
      PER_POSITION_LIMIT: "limited by the per-position cap",
      TOKEN_EXPOSURE_LIMIT: "already at the exposure cap for this token",
      TOTAL_EXPOSURE_LIMIT: "already at the total exposure cap",
      SOURCE_TRADE_SIZE: "capped at what the source itself staked",
      LIQUIDITY_SHARE: "capped at a share of observed liquidity",
      LIQUIDITY_UNKNOWN_CONSERVATIVE:
        "no depth data — capped conservatively",
    };
    return readable[cap] ?? cap;
  }
  if (e.risk_verdict === "REJECT" && e.risk_reasons?.length) {
    return e.risk_reasons[0];
  }
  if (e.decision_reasons?.length) {
    // The first reason is the headline; the rest are score components.
    return e.decision_reasons[0];
  }
  return e.status.replace(/_/g, " ").toLowerCase();
}

function Row({
  label,
  value,
  color,
  mono = true,
}: {
  label: string;
  value: string;
  color?: string;
  mono?: boolean;
}) {
  return (
    <div className="flex items-baseline justify-between gap-3 py-0.5">
      <span className="text-[11px] text-[var(--text-muted)]">{label}</span>
      <span
        className={
          mono
            ? "font-mono text-xs text-[var(--text-secondary)]"
            : "text-xs text-[var(--text-secondary)]"
        }
        style={color ? { color } : undefined}
      >
        {value}
      </span>
    </div>
  );
}

export function SourceVsMine({ event }: { event: ActivityEvent }) {
  const live = event.live_execution;
  const paper = event.paper_execution;
  const copied = Boolean(live || paper);

  return (
    <div className="grid gap-3 lg:grid-cols-2">
      {/* ── SOURCE WALLET ────────────────────────────────────────── */}
      <div className="rounded-lg border border-[var(--border-color)] bg-[var(--bg-tertiary)] p-3">
        <div className="flex items-center justify-between">
          <h5 className="text-[10px] font-bold uppercase tracking-wider text-[var(--text-muted)]">
            Source wallet
          </h5>
          <span className="font-mono text-[10px] text-[var(--text-muted)]">
            {short(event.wallet, 10)}
          </span>
        </div>
        <div className="mt-2">
          <Row
            label="Action"
            value={`${event.side} ${event.token_symbol ?? short(event.token)}`}
            mono={false}
          />
          <Row label="Amount staked" value={`${num(event.value_sol)} SOL`} />
          <Row label="Quantity" value={num(event.source_quantity, 2)} />
          <Row label="Price" value={`${num(event.source_price_sol, 8)} SOL`} />
          <Row label="Venue" value={event.dex ?? "—"} mono={false} />
          <Row label="Transaction" value={short(event.signature, 10)} />
          <Row
            label="Time"
            value={
              event.block_time
                ? new Date(event.block_time).toLocaleTimeString()
                : "—"
            }
            mono={false}
          />
        </div>
      </div>

      {/* ── MY WALLET ────────────────────────────────────────────── */}
      <div
        className="rounded-lg border p-3"
        style={{
          borderColor: copied
            ? "var(--accent-green)"
            : "var(--border-color)",
          background: copied
            ? "rgba(34,197,94,.04)"
            : "var(--bg-tertiary)",
        }}
      >
        <div className="flex items-center justify-between">
          <h5 className="text-[10px] font-bold uppercase tracking-wider text-[var(--text-muted)]">
            My wallet
          </h5>
          <span
            className="rounded-full px-2 py-0.5 text-[10px] font-bold"
            style={{
              background: live
                ? "rgba(239,68,68,.15)"
                : paper
                ? "rgba(148,163,184,.15)"
                : "rgba(148,163,184,.1)",
              color: live
                ? "var(--accent-red)"
                : paper
                ? "var(--text-secondary)"
                : "var(--text-muted)",
            }}
          >
            {live ? "LIVE" : paper ? "PAPER" : "NOT COPIED"}
          </span>
        </div>

        {/* Real fill. Never shares a slot with the simulated one. */}
        {live && (
          <div className="mt-2">
            <Row
              label="Amount invested"
              value={`${num(live.notional_sol)} SOL`}
            />
            <Row label="Quantity received" value={num(live.quantity, 2)} />
            <Row
              label="Execution price"
              value={`${num(live.entry_price_sol, 8)} SOL`}
            />
            <Row label="Fees" value={`${num(live.fees_sol, 6)} SOL`} />
            <Row
              label="Status"
              value={live.is_open ? "OPEN" : "CLOSED"}
              mono={false}
            />
            <Row
              label="Unrealised"
              value={
                live.unrealized_pnl_sol === null
                  ? `— (${live.mark_quality})`
                  : `${signed(live.unrealized_pnl_sol)} SOL`
              }
              color={pnlColor(live.unrealized_pnl_sol)}
            />
            {!live.is_open && (
              <Row
                label="Realised"
                value={`${signed(live.realized_pnl_sol)} SOL`}
                color={pnlColor(live.realized_pnl_sol)}
              />
            )}
            <Row label="Transaction" value={short(live.entry_signature, 10)} />
            {live.error && (
              <p className="mt-2 text-[11px] text-[var(--accent-yellow)]">
                {live.error}
              </p>
            )}
          </div>
        )}

        {/* Simulated fill. */}
        {!live && paper && (
          <div className="mt-2">
            <Row
              label="Amount invested"
              value={`${num(paper.notional_sol)} SOL`}
            />
            <Row label="Quantity received" value={num(paper.quantity, 2)} />
            <Row
              label="Fill price"
              value={`${num(paper.fill_price_sol, 8)} SOL`}
            />
            <Row label="Fees" value={`${num(paper.fees_sol, 6)} SOL`} />
            {event.position && (
              <>
                <Row
                  label="Status"
                  value={event.position.is_open ? "OPEN" : "CLOSED"}
                  mono={false}
                />
                <Row
                  label="Unrealised"
                  value={
                    event.position.unrealized_pnl_sol === null
                      ? `— (${event.position.mark_quality})`
                      : `${signed(event.position.unrealized_pnl_sol)} SOL`
                  }
                  color={pnlColor(event.position.unrealized_pnl_sol)}
                />
                {!event.position.is_open && (
                  <Row
                    label="Realised"
                    value={`${signed(event.position.realized_pnl_sol)} SOL`}
                    color={pnlColor(event.position.realized_pnl_sol)}
                  />
                )}
              </>
            )}
            <p className="mt-2 text-[10px] text-[var(--text-muted)]">
              Simulated — no transaction was sent and no funds moved.
            </p>
          </div>
        )}

        {/* Not copied. A refusal is an outcome, and it has a reason. */}
        {!copied && (
          <div className="mt-2">
            <Row
              label="Decision"
              value={event.decision ?? "pending"}
              mono={false}
            />
            <Row
              label="Sized to"
              value={
                event.sizing?.approved_notional_sol != null
                  ? `${num(event.sizing.approved_notional_sol)} SOL`
                  : "—"
              }
            />
            <Row
              label="Capital free"
              value={
                event.sizing?.available_capital_sol != null
                  ? `${num(event.sizing.available_capital_sol)} SOL`
                  : "—"
              }
            />
            <div className="mt-2 rounded border border-[var(--border-color)] bg-[var(--bg-primary)] px-2 py-1.5">
              <p className="text-[10px] uppercase tracking-wider text-[var(--text-muted)]">
                Why not copied
              </p>
              <p className="mt-0.5 text-[11px] text-[var(--text-secondary)]">
                {refusalReason(event)}
              </p>
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
