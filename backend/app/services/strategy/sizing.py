"""Position sizing — how much of OUR capital a source trade is worth.

THE ONE SIZING IMPLEMENTATION. `StrategyRuntime` delegates here; nothing
else may compute a notional. Two sizing rules would be the same defect
the project already fixed for decisions, where `live.py` and
`backtest_engine._decide` each had their own idea of what a COPY was.

WHAT THIS REPLACES
------------------
    notional = cash * (base_position_pct / 100) * size_multiplier

One line, three problems on a ~1 SOL account:

  1. It produced 0.005-0.02 SOL. Against ~0.0012 SOL of unavoidable sunk
     fees that is 6-24% of the position lost to costs before slippage,
     and the account cannot even fund the 0.00204 SOL token-account rent
     reliably once several positions are open.
  2. `source_value_sol` was carried in the context and never read. The
     size of the trade being copied had no influence on the copy.
  3. Nothing recorded WHY a size was chosen, so a rejection was
     indistinguishable from a decision not to trade.

THE LADDER
----------
Sizing is a request reduced by a series of independent caps. Each cap is
evaluated, recorded, and kept whether or not it bound — an audit needs
to see the constraint that did NOT apply as much as the one that did.

    requested   = equity x BASE_POSITION_PCT x conviction
    caps        = CASH, PER_POSITION, TOKEN_EXPOSURE, TOTAL_EXPOSURE,
                  SOURCE_SIZE, LIQUIDITY
    approved    = min(requested, *caps)
    viability   = approved >= MIN_VIABLE and sunk_cost/approved <= ratio

The result is deterministic: identical inputs give an identical size and
an identical explanation. No randomness, no model, no LLM.

LIQUIDITY, AND NOT PRETENDING
-----------------------------
`liquidity_proxy_sol` sums the SOL volume of prints WE have stored for
the token in the preceding 30 minutes. For a token first seen moments
ago that is the source's own buy and nothing else. It is a volume proxy,
not pool depth, and for a fresh meme coin it is close to no information.

The previous behaviour was to veto below $1000 of proxy liquidity, which
at the configured reference rate rejected every source buy under 5 SOL —
most meme-coin buys, and precisely the case this product exists to copy.

So unknown liquidity SIZES DOWN rather than vetoing, and says so. The
outcome carries a `liquidity_quality` label that follows the decision
into the database and onto the dashboard, because the one thing that
must never happen is the system quietly treating an absent depth signal
as a reliable one.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from app.core.config import settings

# ── Sizing methods ──────────────────────────────────────────────────
METHOD_CONVICTION_LADDER = "CONVICTION_LADDER_V1"

# ── Constraint names. Stable strings: they are persisted. ───────────
CAP_CASH = "CASH_AFTER_RESERVE"
CAP_PER_POSITION = "PER_POSITION_LIMIT"
CAP_TOKEN_EXPOSURE = "TOKEN_EXPOSURE_LIMIT"
CAP_TOTAL_EXPOSURE = "TOTAL_EXPOSURE_LIMIT"
CAP_SOURCE_SIZE = "SOURCE_TRADE_SIZE"
CAP_LIQUIDITY = "LIQUIDITY_SHARE"
CAP_LIQUIDITY_UNKNOWN = "LIQUIDITY_UNKNOWN_CONSERVATIVE"
CAP_REQUESTED = "CONVICTION_REQUEST"

# ── Liquidity quality labels. Persisted; never inferred downstream. ─
LIQ_OBSERVED_PROXY = "OBSERVED_VOLUME_PROXY"
LIQ_UNKNOWN = "UNKNOWN_NO_DEPTH_DATA"

# ── Rejection reasons ───────────────────────────────────────────────
REJECT_NO_CONVICTION = "NO_CONVICTION"
REJECT_NO_CAPITAL = "NO_CAPITAL_AVAILABLE"
REJECT_BELOW_MIN_VIABLE = "BELOW_MIN_VIABLE_NOTIONAL"
REJECT_COST_DOMINATES = "FIXED_COSTS_DOMINATE"
REJECT_LIMIT_EXHAUSTED = "RISK_LIMIT_EXHAUSTED"


@dataclass
class SizingConstraint:
    """One cap, whether or not it bound.

    `applied=False` means the input for this cap was unavailable, which
    is a materially different statement from "it allowed everything".
    """

    name: str
    cap_sol: Optional[float]
    applied: bool
    binding: bool = False
    detail: str = ""

    def as_dict(self) -> dict:
        return {
            "name": self.name,
            "cap_sol": self.cap_sol,
            "applied": self.applied,
            "binding": self.binding,
            "detail": self.detail,
        }


@dataclass
class SizingInputs:
    """Everything sizing may legitimately see."""

    conviction_multiplier: float
    equity_sol: float
    cash_sol: float
    total_exposure_sol: float = 0.0
    token_exposure_sol: float = 0.0
    source_value_sol: Optional[float] = None
    liquidity_sol: Optional[float] = None
    #: How many independent prints produced `liquidity_sol`. One print is
    #: the source's own trade and is NOT depth evidence — see
    #: `_cap_liquidity`. None means the caller did not measure it, which
    #: is treated as "not enough evidence" rather than "plenty".
    liquidity_prints: Optional[int] = None
    #: How large this trade is by the SOURCE's own standards, as a
    #: multiplier on the request. 1.0 is neutral and is what every
    #: caller gets that does not supply it, so adding this signal
    #: changed no existing behaviour.
    #:
    #: It scales the REQUEST rather than joining the cap list, because
    #: caps may only reduce — see `source_conviction` for why that
    #: invariant matters.
    source_conviction_multiplier: float = 1.0
    #: The human-readable reason for the multiplier, carried into the
    #: outcome so a size can be explained without recomputing it.
    source_conviction_detail: Optional[str] = None


@dataclass
class SizingOutcome:
    """A size, and the complete reason it is that size."""

    approved_notional_sol: float = 0.0
    requested_notional_sol: float = 0.0
    method: str = METHOD_CONVICTION_LADDER
    binding_constraint: Optional[str] = None
    liquidity_quality: str = LIQ_UNKNOWN
    constraints: List[SizingConstraint] = field(default_factory=list)
    rejected: bool = False
    rejection_reason: Optional[str] = None
    reasons: List[str] = field(default_factory=list)

    # Capital context, recorded so a past decision can be re-read without
    # guessing what the account looked like at the time.
    available_capital_sol: float = 0.0
    fee_reserve_sol: float = 0.0
    estimated_sunk_cost_sol: float = 0.0
    #: What the source staked, in SOL. Carried on the OUTCOME rather than
    #: left in the caller's context because it is the single most useful
    #: number for reading a past decision back — "they bet this, we bet
    #: that" — and reconstructing it later from a Signal is not possible:
    #: `signals` stores source value in USD, never SOL.
    source_value_sol: Optional[float] = None
    #: The source-conviction signal that scaled the request, and why.
    source_conviction_multiplier: float = 1.0
    source_conviction_detail: Optional[str] = None

    def as_dict(self) -> dict:
        return {
            "approved_notional_sol": self.approved_notional_sol,
            "requested_notional_sol": self.requested_notional_sol,
            "method": self.method,
            "binding_constraint": self.binding_constraint,
            "liquidity_quality": self.liquidity_quality,
            "rejected": self.rejected,
            "rejection_reason": self.rejection_reason,
            "available_capital_sol": self.available_capital_sol,
            "source_value_sol": self.source_value_sol,
            "fee_reserve_sol": self.fee_reserve_sol,
            "estimated_sunk_cost_sol": self.estimated_sunk_cost_sol,
            "constraints": [c.as_dict() for c in self.constraints],
            "reasons": self.reasons,
        }


class PositionSizer:
    """Deterministic, explainable position sizing.

    Configuration is read at construction so a caller can size against
    an explicit policy (a backtest sweeping limits, say) without mutating
    global settings. The default is the deployed configuration.
    """

    def __init__(
        self,
        *,
        base_position_pct: Optional[float] = None,
        max_position_pct: Optional[float] = None,
        max_token_exposure_pct: Optional[float] = None,
        max_total_exposure_pct: Optional[float] = None,
        max_source_fraction: Optional[float] = None,
        max_liquidity_share_pct: Optional[float] = None,
        unknown_liquidity_cap_pct: Optional[float] = None,
        fee_reserve_sol: Optional[float] = None,
        min_viable_notional_sol: Optional[float] = None,
        max_fixed_cost_ratio: Optional[float] = None,
        est_sunk_fee_sol: Optional[float] = None,
        min_liquidity_prints: Optional[int] = None,
    ):
        s = settings
        self.base_position_pct = _pick(base_position_pct, s.BASE_POSITION_PCT)
        self.max_position_pct = _pick(max_position_pct, s.MAX_POSITION_PCT)
        self.max_token_exposure_pct = _pick(
            max_token_exposure_pct, s.MAX_TOKEN_EXPOSURE_PCT
        )
        self.max_total_exposure_pct = _pick(
            max_total_exposure_pct, s.MAX_TOTAL_EXPOSURE_PCT
        )
        self.max_source_fraction = _pick(
            max_source_fraction, s.MAX_SOURCE_FRACTION
        )
        self.max_liquidity_share_pct = _pick(
            max_liquidity_share_pct, s.MAX_LIQUIDITY_SHARE_PCT
        )
        self.unknown_liquidity_cap_pct = _pick(
            unknown_liquidity_cap_pct, s.UNKNOWN_LIQUIDITY_CAP_PCT
        )
        self.fee_reserve_sol = _pick(fee_reserve_sol, s.FEE_RESERVE_SOL)
        self.min_viable_notional_sol = _pick(
            min_viable_notional_sol, s.MIN_VIABLE_NOTIONAL_SOL
        )
        self.max_fixed_cost_ratio = _pick(
            max_fixed_cost_ratio, s.MAX_FIXED_COST_RATIO
        )
        self.est_sunk_fee_sol = _pick(est_sunk_fee_sol, s.EST_SUNK_FEE_SOL)
        self.min_liquidity_prints = int(
            _pick(min_liquidity_prints, s.MIN_LIQUIDITY_PRINTS)
        )

    # ── The one entry point ─────────────────────────────────────────

    def size(self, inp: SizingInputs) -> SizingOutcome:
        """Compute the copy size and the complete reason for it."""
        out = SizingOutcome()
        out.fee_reserve_sol = self.fee_reserve_sol
        out.estimated_sunk_cost_sol = self.est_sunk_fee_sol
        # Set first, so it survives every early return below. A refusal
        # needs the source size recorded just as much as an approval.
        out.source_value_sol = inp.source_value_sol

        # Conviction of zero is a decision not to trade, not a sizing
        # failure. Reported distinctly so "the strategy said no" is never
        # confused with "we could not fund it".
        if inp.conviction_multiplier <= 0:
            out.rejected = True
            out.rejection_reason = REJECT_NO_CONVICTION
            out.reasons.append(
                "Conviction multiplier is zero — the strategy did not ask "
                "for exposure."
            )
            return out

        # ── Reserve first. Capital that must pay fees is not capital ──
        spendable = max(0.0, inp.cash_sol - self.fee_reserve_sol)
        out.available_capital_sol = spendable

        if spendable <= 0:
            out.rejected = True
            out.rejection_reason = REJECT_NO_CAPITAL
            out.reasons.append(
                f"No spendable capital: {inp.cash_sol:.6f} SOL cash is at or "
                f"below the {self.fee_reserve_sol:.6f} SOL fee reserve. The "
                f"reserve is held back deliberately — a position that cannot "
                f"pay its own exit fee is not tradeable."
            )
            return out

        # ── The request ─────────────────────────────────────────────
        # OUR conviction (the wallet's score) x THEIRS (how large this
        # trade is by their own standards). The second defaults to 1.0,
        # so a caller that does not measure it sizes exactly as before.
        #
        # This multiplies the REQUEST and not a cap. Every cap below
        # still binds, so the most an unusually confident source can do
        # is move us up to our own configured limits — never past them.
        source_mult = inp.source_conviction_multiplier
        if source_mult is None or source_mult <= 0:
            source_mult = 1.0
        out.source_conviction_multiplier = source_mult
        out.source_conviction_detail = inp.source_conviction_detail

        requested = (
            inp.equity_sol
            * (self.base_position_pct / 100.0)
            * inp.conviction_multiplier
            * source_mult
        )
        out.requested_notional_sol = round(requested, 9)
        out.constraints.append(SizingConstraint(
            name=CAP_REQUESTED, cap_sol=round(requested, 9), applied=True,
            detail=(
                f"{self.base_position_pct:.1f}% of {inp.equity_sol:.6f} SOL "
                f"equity x {inp.conviction_multiplier:.2f} conviction"
                + (
                    f" x {source_mult:.2f} source conviction"
                    if source_mult != 1.0 else ""
                )
            ),
        ))
        if inp.source_conviction_detail:
            out.reasons.append(inp.source_conviction_detail)

        # ── Caps ────────────────────────────────────────────────────
        self._cap_cash(out, spendable, inp)
        self._cap_per_position(out, inp)
        self._cap_token_exposure(out, inp)
        self._cap_total_exposure(out, inp)
        self._cap_source_size(out, inp)
        self._cap_liquidity(out, inp)

        # ── Reduce ──────────────────────────────────────────────────
        approved = requested
        binding = CAP_REQUESTED
        for c in out.constraints:
            if not c.applied or c.cap_sol is None:
                continue
            if c.cap_sol < approved:
                approved = c.cap_sol
                binding = c.name

        approved = max(0.0, round(approved, 9))
        out.approved_notional_sol = approved
        out.binding_constraint = binding
        for c in out.constraints:
            c.binding = c.name == binding

        # ── Viability ───────────────────────────────────────────────
        #
        # A position too small to be economic is a REJECTION, not a tiny
        # position. Opening one converts capital into fees.
        if approved <= 0:
            out.rejected = True
            out.rejection_reason = REJECT_LIMIT_EXHAUSTED
            out.reasons.append(
                f"Sizing reduced the position to zero — {binding} left no "
                f"headroom."
            )
            return out

        if approved < self.min_viable_notional_sol:
            out.rejected = True
            out.rejection_reason = REJECT_BELOW_MIN_VIABLE
            out.reasons.append(
                f"Position of {approved:.6f} SOL is below the "
                f"{self.min_viable_notional_sol:.6f} SOL minimum "
                f"(limited by {binding}). Trading it would spend a large "
                f"share of the position on fixed costs."
            )
            return out

        cost_ratio = self.est_sunk_fee_sol / approved
        if cost_ratio > self.max_fixed_cost_ratio:
            out.rejected = True
            out.rejection_reason = REJECT_COST_DOMINATES
            out.reasons.append(
                f"Unavoidable fees of {self.est_sunk_fee_sol:.6f} SOL are "
                f"{cost_ratio * 100:.1f}% of a {approved:.6f} SOL position, "
                f"above the {self.max_fixed_cost_ratio * 100:.0f}% limit."
            )
            return out

        out.reasons.append(
            f"Sized to {approved:.6f} SOL, limited by {binding}. Fees are "
            f"{cost_ratio * 100:.1f}% of the position."
        )
        return out

    # ── Individual caps ─────────────────────────────────────────────

    def _cap_cash(self, out, spendable: float, inp: SizingInputs) -> None:
        out.constraints.append(SizingConstraint(
            name=CAP_CASH, cap_sol=round(spendable, 9), applied=True,
            detail=(
                f"{inp.cash_sol:.6f} SOL cash less {self.fee_reserve_sol:.6f} "
                f"SOL held for fees and token-account rent"
            ),
        ))

    def _cap_per_position(self, out, inp: SizingInputs) -> None:
        cap = inp.equity_sol * (self.max_position_pct / 100.0)
        out.constraints.append(SizingConstraint(
            name=CAP_PER_POSITION, cap_sol=round(cap, 9), applied=True,
            detail=f"{self.max_position_pct:.1f}% of equity, hard ceiling",
        ))

    def _cap_token_exposure(self, out, inp: SizingInputs) -> None:
        limit = inp.equity_sol * (self.max_token_exposure_pct / 100.0)
        headroom = limit - inp.token_exposure_sol
        out.constraints.append(SizingConstraint(
            name=CAP_TOKEN_EXPOSURE, cap_sol=round(headroom, 9), applied=True,
            detail=(
                f"{self.max_token_exposure_pct:.1f}% of equity "
                f"({limit:.6f} SOL) less {inp.token_exposure_sol:.6f} SOL "
                f"already held in this token"
            ),
        ))

    def _cap_total_exposure(self, out, inp: SizingInputs) -> None:
        limit = inp.equity_sol * (self.max_total_exposure_pct / 100.0)
        headroom = limit - inp.total_exposure_sol
        out.constraints.append(SizingConstraint(
            name=CAP_TOTAL_EXPOSURE, cap_sol=round(headroom, 9), applied=True,
            detail=(
                f"{self.max_total_exposure_pct:.1f}% of equity "
                f"({limit:.6f} SOL) less {inp.total_exposure_sol:.6f} SOL "
                f"already deployed"
            ),
        ))

    def _cap_source_size(self, out, inp: SizingInputs) -> None:
        """Never stake more than the wallet being copied staked.

        The requirement this satisfies: a source buying 500 SOL cannot be
        copied at 500 SOL, and — the direction that actually bites on a
        small account — a source buying 0.05 SOL must not be copied at
        0.10 SOL just because our limits would allow it. Copying more
        than the source is not copying.
        """
        if inp.source_value_sol is None or inp.source_value_sol <= 0:
            out.constraints.append(SizingConstraint(
                name=CAP_SOURCE_SIZE, cap_sol=None, applied=False,
                detail=(
                    "Source trade size in SOL could not be determined, so "
                    "it did not constrain the copy."
                ),
            ))
            return
        cap = inp.source_value_sol * self.max_source_fraction
        out.constraints.append(SizingConstraint(
            name=CAP_SOURCE_SIZE, cap_sol=round(cap, 9), applied=True,
            detail=(
                f"{self.max_source_fraction:.2f} x the "
                f"{inp.source_value_sol:.6f} SOL the source staked"
            ),
        ))

    def _cap_liquidity(self, out, inp: SizingInputs) -> None:
        """Size against depth when we have a signal; cap hard when we don't.

        Unknown liquidity never vetoes. That was the old behaviour and it
        rejected the product's core case. It sizes down instead, and the
        `liquidity_quality` label makes the uncertainty explicit
        everywhere the decision is read.

        A proxy built from too few prints counts as UNKNOWN, not as a
        small number. This matters more than it looks: for a token first
        seen moments ago the only stored print is the source's own buy,
        so `liquidity_sol` equals the source trade size. Capping at a
        share of that means we could never copy more than ~2% of what the
        source staked — a 0.5 SOL source buy would size to 0.01 SOL and
        then be rejected as uneconomic. That is the flat-$1000-floor
        defect again, reached by a different route, and it is why the
        print COUNT is consulted and not just the volume.
        """
        prints = inp.liquidity_prints
        has_volume = inp.liquidity_sol is not None and inp.liquidity_sol > 0
        enough_prints = (
            prints is not None and prints >= self.min_liquidity_prints
        )

        if not has_volume or not enough_prints:
            out.liquidity_quality = LIQ_UNKNOWN
            cap = inp.equity_sol * (self.unknown_liquidity_cap_pct / 100.0)
            if not has_volume:
                why = "No traded volume observed for this token"
            else:
                why = (
                    f"Only {prints if prints is not None else 0} print(s) "
                    f"observed, below the {self.min_liquidity_prints} needed "
                    f"to treat volume as a depth signal — at this count the "
                    f"figure is largely the source's own trade"
                )
            out.constraints.append(SizingConstraint(
                name=CAP_LIQUIDITY_UNKNOWN, cap_sol=round(cap, 9), applied=True,
                detail=(
                    f"{why}. Capped at {self.unknown_liquidity_cap_pct:.1f}% "
                    f"of equity. This is a conservative substitute for a "
                    f"measurement, not a measurement."
                ),
            ))
            return

        out.liquidity_quality = LIQ_OBSERVED_PROXY
        cap = inp.liquidity_sol * (self.max_liquidity_share_pct / 100.0)
        out.constraints.append(SizingConstraint(
            name=CAP_LIQUIDITY, cap_sol=round(cap, 9), applied=True,
            detail=(
                f"{self.max_liquidity_share_pct:.1f}% of "
                f"{inp.liquidity_sol:.6f} SOL traded volume across {prints} "
                f"prints. Volume is a proxy for depth, not pool depth itself."
            ),
        ))


def _pick(override: Optional[float], default: float) -> float:
    return default if override is None else override


#: The shared sizer. Stateless per call — everything arrives in inputs.
position_sizer = PositionSizer()
