"""How hard did the SOURCE back this trade, by their own standards?

THE SIGNAL THAT WAS BEING THROWN AWAY

`PositionSizer` scales a copy by `conviction_multiplier`, and that value
came entirely from OUR opinion of the wallet — its historical skill
score, mapped through `SIZE_MULTIPLIERS` to 0.25 / 0.5 / 1.0. Nothing
about the trade in front of us reached sizing except as a ceiling.

So a wallet making its routine buy and the same wallet making the
largest buy of its life were sized identically. Measured on this
deployment's own stored history:

    Du737UPJ…   median 0.4835 SOL, largest 78.4922 SOL   —  162x
    4bSUHKxB…   median 1.0141 SOL, largest 53.7681 SOL   —   53x

A trader going 162x their normal size is saying something. Copying that
at the same weight as a 0.48 SOL habit trade discards the one piece of
conviction evidence that is genuinely theirs rather than inferred.

WHY THE MEDIAN OF THEIR OWN TRADES, NOT THEIR PORTFOLIO %

The obvious formulation is "what fraction of their net worth did they
stake", and it is the wrong one here:

  * It needs their portfolio valued. Most of what these wallets hold is
    illiquid meme coins with no reliable price, so the denominator would
    be a guess — and a guess in a denominator is a guess in the answer.
  * They may hold funds across several wallets, and on venues we cannot
    see. A low percentage may mean low conviction or may mean we are
    looking at one of five wallets.
  * It costs a pricing call per position per decision, on a latency
    path, for a number we could not defend.

Their own trade-size distribution needs none of that. It is already in
`wallet_trades`, it is exact rather than estimated, and it answers the
question that actually matters: is this trade unusual FOR THEM?

WHY THE FOURTH ROOT

A 162x trade is not 162x the conviction, and sizing it that way would
hand a single observation control of the book. The ratio is damped hard
and then clamped:

    multiplier = clamp(ratio ** 0.25, FLOOR, CEILING)

        ratio   0.06   0.25    1.0    4.0    16.0    162.0
        mult    0.60   0.71    1.00   1.41   1.50    1.50
                (floor)                      (ceiling)

Sub-linear because size is a noisy proxy for belief; clamped because no
single signal may dominate a ladder of six risk caps.

IT MODULATES THE REQUEST, IT IS NOT A CAP

Deliberately. `PositionSizer` reduces a request by caps and takes the
minimum, so every cap can only ever make a position smaller — that
invariant is what makes the ladder auditable. A signal that can INCREASE
size cannot live in that list without breaking it.

Instead it scales the request BEFORE the caps run, so a high-conviction
copy is still bounded by per-position, token exposure, total exposure,
cash and liquidity exactly as any other. The most an enthusiastic source
can do is push us up to our own configured limits, never past them.

NEUTRAL WHEN IT DOES NOT KNOW

Below `MIN_TRADES` observations the multiplier is exactly 1.0 and says
so. A newly tracked wallet has no established normal, and inventing one
from three trades would make the first few copies of every new wallet
arbitrary.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

#: Observations required before a wallet has a "normal" worth measuring.
#: Ten is enough for a median to be stable against one outlier and low
#: enough that a wallet becomes eligible within a session of ingestion.
MIN_TRADES = 10

#: Damping exponent. See the table above — 0.25 keeps a 16x trade at
#: 2.0 before clamping, which is already at the ceiling.
DAMPING = 0.25

#: The multiplier can never leave this range, whatever the ratio.
FLOOR = 0.6
CEILING = 1.5

#: Labels that travel with the decision, so a size can be explained
#: months later without re-deriving anything.
BASIS_MEASURED = "SOURCE_SIZE_VS_OWN_MEDIAN"
BASIS_INSUFFICIENT_HISTORY = "INSUFFICIENT_SOURCE_HISTORY"
BASIS_NO_TRADE_SIZE = "SOURCE_TRADE_SIZE_UNKNOWN"
BASIS_NO_MEDIAN = "SOURCE_MEDIAN_UNAVAILABLE"


@dataclass
class SourceConviction:
    """A multiplier, and the complete reason it is that value."""

    multiplier: float = 1.0
    basis: str = BASIS_INSUFFICIENT_HISTORY
    ratio: Optional[float] = None
    median_sol: Optional[float] = None
    sample_size: int = 0
    clamped: bool = False
    detail: str = ""

    def as_dict(self) -> dict:
        return {
            "multiplier": self.multiplier,
            "basis": self.basis,
            "ratio": self.ratio,
            "median_sol": self.median_sol,
            "sample_size": self.sample_size,
            "clamped": self.clamped,
            "detail": self.detail,
        }


def assess(
    source_value_sol: Optional[float],
    median_trade_sol: Optional[float],
    sample_size: int,
) -> SourceConviction:
    """Score this trade against the source's own typical size.

    Returns a neutral 1.0 for every case it cannot measure, never a
    guess. A missing signal must leave sizing exactly where it was.
    """
    if source_value_sol is None or source_value_sol <= 0:
        return SourceConviction(
            multiplier=1.0,
            basis=BASIS_NO_TRADE_SIZE,
            sample_size=sample_size,
            detail=(
                "The size of the source's trade could not be determined, "
                "so their conviction did not affect the copy."
            ),
        )

    if sample_size < MIN_TRADES:
        return SourceConviction(
            multiplier=1.0,
            basis=BASIS_INSUFFICIENT_HISTORY,
            sample_size=sample_size,
            detail=(
                f"Only {sample_size} prior trade(s) recorded for this "
                f"wallet; {MIN_TRADES} are needed before it has a normal "
                f"size worth comparing against. Copy sized neutrally."
            ),
        )

    if median_trade_sol is None or median_trade_sol <= 0:
        return SourceConviction(
            multiplier=1.0,
            basis=BASIS_NO_MEDIAN,
            sample_size=sample_size,
            detail=(
                "No usable median trade size for this wallet, so their "
                "conviction did not affect the copy."
            ),
        )

    ratio = source_value_sol / median_trade_sol
    raw = ratio ** DAMPING
    multiplier = min(CEILING, max(FLOOR, raw))

    if multiplier > 1.0:
        shape = (
            f"{ratio:.1f}x their median {median_trade_sol:.4f} SOL — "
            f"an unusually large trade for this wallet"
        )
    elif multiplier < 1.0:
        shape = (
            f"{ratio:.2f}x their median {median_trade_sol:.4f} SOL — "
            f"a small trade by this wallet's standards"
        )
    else:
        shape = f"in line with their median {median_trade_sol:.4f} SOL"

    return SourceConviction(
        multiplier=round(multiplier, 4),
        basis=BASIS_MEASURED,
        ratio=round(ratio, 4),
        median_sol=round(median_trade_sol, 9),
        sample_size=sample_size,
        clamped=raw != multiplier,
        detail=(
            f"Source staked {source_value_sol:.4f} SOL, {shape}. "
            f"Copy scaled x{multiplier:.2f}"
            + (" (clamped)." if raw != multiplier else ".")
        ),
    )
