"""Wallet archetype derivation (F8).

Archetypes are DERIVED from observed behaviour, not hardcoded as facts.
A wallet is only labelled when its own history supports the label; below
that it is `UNCLASSIFIED` with the reason.

The labels are descriptive shorthand for measured behaviour — trade
frequency, holding time, position dispersion and tail dependence. They are
not claims about intent, and nothing in the production path consumes them.
"""

from __future__ import annotations

import statistics
from typing import Optional, List, Dict, Sequence, Any

INSUFFICIENT = "INSUFFICIENT_SAMPLE"
UNCLASSIFIED = "UNCLASSIFIED"

# A wallet needs enough closed trades before its behaviour means anything.
MIN_TRADES_TO_CLASSIFY = 15

# Behavioural cut-points, stated explicitly so a reader can disagree with
# them. These describe the wallet; they do not gate any decision.
FAST_HOLD_SECONDS = 15 * 60
SLOW_HOLD_SECONDS = 6 * 3600
HIGH_FREQUENCY_PER_DAY = 5.0
LOW_FREQUENCY_PER_DAY = 0.5
HIGH_TAIL_DEPENDENCE_PCT = 60.0


def classify_wallet(rows: Sequence[dict]) -> dict:
    """Derive one wallet's archetype from its observations."""
    if len(rows) < MIN_TRADES_TO_CLASSIFY:
        return {
            "archetype": UNCLASSIFIED,
            "status": INSUFFICIENT,
            "n": len(rows),
            "required": MIN_TRADES_TO_CLASSIFY,
            "reason": (
                f"{len(rows)} observation(s); at least "
                f"{MIN_TRADES_TO_CLASSIFY} are required before behaviour "
                f"can be characterised."
            ),
        }

    returns = [
        r["target"]["executable_return_pct"] for r in rows
        if r["target"].get("executable_return_pct") is not None
    ]
    pnls = [
        r["target"]["executable_pnl_sol"] for r in rows
        if r["target"].get("executable_pnl_sol") is not None
    ]
    holds = [
        r["target"].get("hold_seconds") for r in rows
        if r["target"].get("hold_seconds") is not None
    ]
    freqs = [
        r["features"].get("trades_per_day") for r in rows
        if r["features"].get("trades_per_day") is not None
    ]
    sizes = [
        r["features"].get("source_position_sol") for r in rows
        if r["features"].get("source_position_sol") is not None
    ]
    concentration = [
        r["features"].get("token_concentration_pct") for r in rows
        if r["features"].get("token_concentration_pct") is not None
    ]

    if not returns:
        return {
            "archetype": UNCLASSIFIED,
            "status": INSUFFICIENT,
            "n": len(rows),
            "reason": "No executable outcome could be computed for this wallet.",
        }

    median_hold = statistics.median(holds) if holds else None
    median_freq = statistics.median(freqs) if freqs else None
    wins = [r for r in returns if r > 0]

    # Tail dependence: share of gross profit from the top decile.
    winning_pnls = sorted((p for p in pnls if p > 0), reverse=True)
    tail_dependence = None
    if len(winning_pnls) >= 3 and sum(winning_pnls) > 0:
        k = max(1, int(round(len(winning_pnls) * 0.10)))
        tail_dependence = round(
            sum(winning_pnls[:k]) / sum(winning_pnls) * 100.0, 2
        )

    # ── Derive the label ──
    archetype = UNCLASSIFIED
    basis: List[str] = []

    if median_hold is not None and median_hold <= FAST_HOLD_SECONDS:
        if median_freq is not None and median_freq >= HIGH_FREQUENCY_PER_DAY:
            archetype = "SNIPER"
            basis.append(
                f"median hold {median_hold:.0f}s and {median_freq:.1f} "
                f"trades/day"
            )
        else:
            archetype = "FAST_SCALPER"
            basis.append(f"median hold {median_hold:.0f}s")
    elif median_hold is not None and median_hold >= SLOW_HOLD_SECONDS:
        archetype = "SWING_TRADER"
        basis.append(f"median hold {median_hold / 3600:.1f}h")
    elif median_freq is not None and median_freq >= HIGH_FREQUENCY_PER_DAY:
        archetype = "HIGH_FREQUENCY"
        basis.append(f"{median_freq:.1f} trades/day")
    elif median_freq is not None and median_freq <= LOW_FREQUENCY_PER_DAY:
        archetype = "LOW_FREQUENCY"
        basis.append(f"{median_freq:.2f} trades/day")
    else:
        archetype = "MOMENTUM"
        basis.append("intermediate hold time and trade frequency")

    # Tail dependence qualifies the label rather than replacing it.
    if tail_dependence is not None and tail_dependence >= HIGH_TAIL_DEPENDENCE_PCT:
        basis.append(f"top decile supplies {tail_dependence}% of gross profit")
        archetype = f"{archetype}/TAIL_DEPENDENT"

    expectancy = round(sum(returns) / len(returns), 4)
    return {
        "archetype": archetype,
        "status": "OK",
        "n": len(rows),
        "classification_basis": "; ".join(basis),
        "win_rate_pct": round(len(wins) / len(returns) * 100.0, 2),
        "expectancy_pct": expectancy,
        "median_return_pct": round(statistics.median(returns), 4),
        "median_hold_seconds": median_hold,
        "median_trades_per_day": (
            round(median_freq, 4) if median_freq is not None else None
        ),
        "tail_dependence_pct": tail_dependence,
        "median_position_sol": (
            round(statistics.median(sizes), 6) if sizes else None
        ),
        "median_token_concentration_pct": (
            round(statistics.median(concentration), 2) if concentration else None
        ),
        "execution_sensitivity_pct": _execution_sensitivity(rows),
        "copy_rate_pct": round(
            sum(1 for r in rows if r.get("copied")) / len(rows) * 100.0, 2
        ),
        "copyability": _copyability(expectancy, rows),
        "caveat": (
            "Derived from this wallet's own history. Archetype labels are "
            "descriptive of measured behaviour, not statements of intent, "
            "and no production decision consumes them."
        ),
    }


def _execution_sensitivity(rows: Sequence[dict]) -> Optional[float]:
    """Median gap between source return and executable return."""
    gaps = []
    for r in rows:
        src = r["target"].get("source_return_pct")
        exe = r["target"].get("executable_return_pct")
        if src is not None and exe is not None:
            gaps.append(src - exe)
    return round(statistics.median(gaps), 4) if gaps else None


def _copyability(expectancy: float, rows: Sequence[dict]) -> str:
    """Whether copying this wallet was executable-positive at all."""
    funded = [r for r in rows if r["target"].get("funded")]
    if len(funded) < MIN_TRADES_TO_CLASSIFY:
        return INSUFFICIENT
    if expectancy > 0:
        return "EXECUTABLE_POSITIVE"
    return "EXECUTABLE_NEGATIVE"


def derive_archetypes(rows: Sequence[dict]) -> dict:
    """Group observations by wallet and characterise each (F8)."""
    by_wallet: Dict[str, List[dict]] = {}
    for r in rows:
        by_wallet.setdefault(r["wallet_address"], []).append(r)

    wallets = {
        addr: classify_wallet(rs) for addr, rs in sorted(by_wallet.items())
    }
    classified = [
        w for w in wallets.values() if w["archetype"] != UNCLASSIFIED
    ]

    return {
        "status": "OK" if classified else INSUFFICIENT,
        "wallets_examined": len(wallets),
        "wallets_classified": len(classified),
        "wallets": wallets,
        "reason": (
            "" if classified else
            f"No wallet reached {MIN_TRADES_TO_CLASSIFY} observations, so "
            f"no archetype could be derived."
        ),
        "distinct_archetypes": sorted({
            w["archetype"] for w in classified
        }),
        "caveat": (
            "With very few wallets, archetype comparisons describe these "
            "specific wallets and do not generalise to a population."
        ),
    }
