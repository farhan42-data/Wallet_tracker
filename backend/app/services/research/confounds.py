"""Confound checks for feature findings (F6 rigour).

When nearly every feature correlates with the outcome, the usual cause is
not that everything is predictive — it is that something else drives both.
Two confounds dominate this dataset:

1. **Wallet identity.** Test rows pool several wallets. Any feature that
   is roughly constant within a wallet but differs between wallets (trade
   frequency, completed-trade count, closed ratio) will correlate with the
   outcome simply because some wallets did better than others. That is a
   statement about which wallets were sampled, not about a trade.

2. **Time.** If later trades did better, any feature that drifts with time
   inherits that correlation. `completed_trade_count` mechanically rises
   over a wallet's life, so it is a clock in disguise.

A finding that survives neither check is reported as CONFOUNDED. This is
the difference between a discovery and an artefact.
"""

from __future__ import annotations

import math
import statistics
from typing import Optional, List, Dict, Sequence, Any

from app.services.research.analysis import _pearson, _ranks, spearman

INSUFFICIENT = "INSUFFICIENT_SAMPLE"

# Within-wallet correlation needs a usable number of rows per wallet.
MIN_ROWS_PER_WALLET = 20
P_THRESHOLD = 0.05


def wallet_composition(rows: Sequence[dict]) -> dict:
    """How the test sample is distributed across wallets."""
    counts: Dict[str, int] = {}
    for r in rows:
        counts[r["wallet_address"]] = counts.get(r["wallet_address"], 0) + 1
    total = sum(counts.values())
    ranked = sorted(counts.items(), key=lambda kv: -kv[1])
    return {
        "total_rows": total,
        "wallets": len(counts),
        "per_wallet": [{"wallet": w, "rows": n} for w, n in ranked],
        "largest_wallet_share_pct": (
            round(ranked[0][1] / total * 100.0, 2) if total else None
        ),
        "single_wallet_dominates": bool(
            total and ranked[0][1] / total >= 0.8
        ),
    }


def time_trend(rows: Sequence[dict], seed: int = 20260816) -> dict:
    """Does the outcome itself drift over the test period?

    If it does, every time-correlated feature inherits that drift.
    """
    pairs = [
        (i, r["target"].get("executable_return_pct"))
        for i, r in enumerate(
            sorted(rows, key=lambda x: x["entry_time"])
        )
    ]
    pairs = [(x, y) for x, y in pairs if y is not None]
    if len(pairs) < 20:
        return {
            "status": INSUFFICIENT,
            "n": len(pairs),
            "reason": "Too few settled outcomes to test for a time trend.",
        }
    res = spearman([p[0] for p in pairs], [p[1] for p in pairs], seed=seed)
    res["interpretation"] = (
        "Rank correlation between chronological position and executable "
        "return. A significant value means outcomes drifted over the test "
        "period, so any feature that drifts with time will correlate with "
        "the outcome without predicting anything."
    )
    return res


def within_wallet_correlation(
    rows: Sequence[dict], feature: str, seed: int = 20260816
) -> dict:
    """Correlation computed inside each wallet, then combined.

    Removes between-wallet differences entirely: if a feature still tracks
    the outcome among trades of the SAME wallet, it is telling us something
    about the trade rather than about which wallet we happened to sample.
    """
    by_wallet: Dict[str, List[dict]] = {}
    for r in rows:
        by_wallet.setdefault(r["wallet_address"], []).append(r)

    per_wallet = []
    constant_within = 0
    eligible_wallets = 0
    for addr, rs in sorted(by_wallet.items()):
        xs = [r["features"].get(feature) for r in rs]
        ys = [r["target"].get("executable_return_pct") for r in rs]
        usable = [
            (x, y) for x, y in zip(xs, ys) if x is not None and y is not None
        ]
        if len(usable) < MIN_ROWS_PER_WALLET:
            continue
        eligible_wallets += 1
        res = spearman(
            [u[0] for u in usable], [u[1] for u in usable], seed=seed
        )
        # A feature that never varies inside a wallet is a wallet ATTRIBUTE,
        # not a trade signal. That is the confound itself, not a gap.
        if res.get("status") == "NO_VARIANCE":
            constant_within += 1
        elif res.get("status") == "OK":
            per_wallet.append({
                "wallet": addr,
                "n": res["n"],
                "rho": res["rho"],
                "p_value": res["p_value"],
                "significant": res["p_value"] < P_THRESHOLD,
            })

    if not per_wallet:
        if constant_within:
            return {
                "status": "CONSTANT_WITHIN_WALLET",
                "feature": feature,
                "wallets_tested": eligible_wallets,
                "wallets_constant": constant_within,
                "wallets_significant": 0,
                "reason": (
                    f"{feature} does not vary within a wallet in "
                    f"{constant_within} of {eligible_wallets} eligible "
                    f"wallet(s). It describes the wallet, not the trade, so "
                    f"any pooled correlation is a between-wallet effect."
                ),
            }
        return {
            "status": INSUFFICIENT,
            "feature": feature,
            "wallets_tested": 0,
            "reason": (
                f"No wallet contributed {MIN_ROWS_PER_WALLET}+ rows with "
                f"both {feature} and an outcome, so the between-wallet "
                f"confound cannot be removed."
            ),
        }

    sig = [w for w in per_wallet if w["significant"]]
    return {
        "status": "OK",
        "feature": feature,
        "wallets_tested": len(per_wallet),
        "wallets_constant": constant_within,
        "wallets_significant": len(sig),
        "median_within_wallet_rho": round(
            statistics.median([w["rho"] for w in per_wallet]), 4
        ),
        "per_wallet": per_wallet,
    }


def _partial_rank_correlation(
    xs: Sequence[float], ys: Sequence[float], ts: Sequence[float]
) -> Any:
    """Spearman between x and y with the effect of t removed.

    Standard partial correlation on ranks. Needed because outcomes drift
    over the test period: a feature that merely advances with time (a trade
    counter, say) would otherwise inherit that drift and look predictive.
    """
    rx, ry, rt = _ranks(xs), _ranks(ys), _ranks(ts)
    r_xy = _pearson(rx, ry)
    r_xt = _pearson(rx, rt)
    r_yt = _pearson(ry, rt)
    if r_xy is None or r_xt is None or r_yt is None:
        return None
    denom = math.sqrt(max(0.0, (1 - r_xt ** 2) * (1 - r_yt ** 2)))
    if denom < 1e-12:
        # The feature (or the outcome) is perfectly explained by time. The
        # partial correlation is undefined — and that is the strongest
        # possible evidence of a time confound, not a reason to skip.
        return "COLLINEAR_WITH_TIME"
    return (r_xy - r_xt * r_yt) / denom


def time_adjusted_within_wallet(
    rows: Sequence[dict], feature: str
) -> dict:
    """Within-wallet correlation with chronology partialled out."""
    by_wallet: Dict[str, List[dict]] = {}
    for r in rows:
        by_wallet.setdefault(r["wallet_address"], []).append(r)

    per_wallet = []
    collinear = 0
    for addr, rs in sorted(by_wallet.items()):
        rs = sorted(rs, key=lambda r: r["entry_time"])
        triples = [
            (r["features"].get(feature),
             r["target"].get("executable_return_pct"),
             float(i))
            for i, r in enumerate(rs)
        ]
        triples = [
            t for t in triples if t[0] is not None and t[1] is not None
        ]
        if len(triples) < MIN_ROWS_PER_WALLET:
            continue
        rho = _partial_rank_correlation(
            [t[0] for t in triples],
            [t[1] for t in triples],
            [t[2] for t in triples],
        )
        if rho is None:
            continue
        if rho == "COLLINEAR_WITH_TIME":
            collinear += 1
            per_wallet.append({
                "wallet": addr,
                "n": len(triples),
                "partial_rho": 0.0,
                "collinear_with_time": True,
            })
            continue
        per_wallet.append({
            "wallet": addr,
            "n": len(triples),
            "partial_rho": round(rho, 4),
        })

    if not per_wallet:
        return {
            "status": INSUFFICIENT,
            "feature": feature,
            "reason": (
                "No wallet had enough varying rows to partial out time."
            ),
        }

    rhos = [w["partial_rho"] for w in per_wallet]
    # A weak partial correlation means most of the apparent signal was the
    # time trend, not the feature. A collinear wallet contributes nothing.
    material = [
        w for w in per_wallet
        if abs(w["partial_rho"]) >= 0.2 and not w.get("collinear_with_time")
    ]
    return {
        "status": "OK",
        "feature": feature,
        "wallets_tested": len(per_wallet),
        "wallets_collinear_with_time": collinear,
        "median_partial_rho": round(statistics.median(rhos), 4),
        "wallets_with_material_effect": len(material),
        "per_wallet": per_wallet,
    }


def assess_feature(
    rows: Sequence[dict],
    feature: str,
    pooled: dict,
    seed: int = 20260816,
) -> dict:
    """Classify a pooled finding once confounds are accounted for."""
    within = within_wallet_correlation(rows, feature, seed=seed)
    detrended = time_adjusted_within_wallet(rows, feature)
    pooled_sig = (
        pooled.get("status") == "OK"
        and (pooled.get("p_value") is not None)
        and pooled["p_value"] < P_THRESHOLD
    )

    if not pooled_sig:
        verdict = "NO_EVIDENCE"
        reason = "No significant pooled correlation to begin with."
    elif within.get("status") == "CONSTANT_WITHIN_WALLET":
        verdict = "CONFOUNDED_BY_WALLET"
        reason = within["reason"]
    elif within.get("status") != "OK":
        verdict = "UNVERIFIABLE"
        reason = (
            "Pooled correlation is significant, but no single wallet has "
            "enough rows to check whether it survives within a wallet. It "
            "may be a between-wallet artefact."
        )
    elif within["wallets_significant"] > 0:
        if detrended.get("status") == "OK" and \
                detrended["wallets_with_material_effect"] == 0:
            verdict = "CONFOUNDED_BY_TIME"
            if detrended.get("wallets_collinear_with_time"):
                reason = (
                    f"The feature is collinear with chronology in "
                    f"{detrended['wallets_collinear_with_time']} wallet(s) — "
                    f"it is a clock in disguise, so its correlation with the "
                    f"outcome carries no information about the trade."
                )
            else:
                reason = (
                    f"Significant within a wallet, but once chronology is "
                    f"partialled out the effect collapses (median partial "
                    f"rho {detrended['median_partial_rho']}). Outcomes "
                    f"drifted over the test period and this feature drifts "
                    f"with them."
                )
        else:
            verdict = "SURVIVES_WITHIN_WALLET"
            reason = (
                f"Significant within {within['wallets_significant']} of "
                f"{within['wallets_tested']} wallet(s) individually, and "
                f"survives partialling out chronology "
                f"(median partial rho {detrended.get('median_partial_rho')})."
            )
    else:
        verdict = "CONFOUNDED_BY_WALLET"
        reason = (
            f"Significant when wallets are pooled, but not within any of "
            f"the {within['wallets_tested']} wallet(s) tested individually. "
            f"The correlation reflects which wallets were sampled, not the "
            f"feature."
        )

    return {
        "feature": feature,
        "pooled": pooled,
        "within_wallet": within,
        "time_adjusted": detrended,
        "confound_verdict": verdict,
        "reason": reason,
    }


def run_confound_analysis(
    rows: Sequence[dict],
    features_report: Sequence[dict],
    seed: int = 20260816,
) -> dict:
    """Full confound pass over every pooled feature finding."""
    assessments = [
        assess_feature(rows, f["feature"], f.get("spearman") or {}, seed=seed)
        for f in features_report
    ]
    survives = [
        a for a in assessments
        if a["confound_verdict"] == "SURVIVES_WITHIN_WALLET"
    ]
    confounded = [
        a for a in assessments if a["confound_verdict"] == "CONFOUNDED_BY_WALLET"
    ]
    time_confounded = [
        a for a in assessments if a["confound_verdict"] == "CONFOUNDED_BY_TIME"
    ]
    unverifiable = [
        a for a in assessments if a["confound_verdict"] == "UNVERIFIABLE"
    ]

    return {
        "status": "OK",
        "wallet_composition": wallet_composition(rows),
        "time_trend": time_trend(rows, seed=seed),
        "assessments": assessments,
        "survives_within_wallet": [a["feature"] for a in survives],
        "confounded_by_wallet": [a["feature"] for a in confounded],
        "confounded_by_time": [a["feature"] for a in time_confounded],
        "unverifiable": [a["feature"] for a in unverifiable],
        "headline": (
            f"{len(survives)} feature(s) survived both the within-wallet "
            f"and time-adjusted checks, {len(confounded)} were confounded by "
            f"wallet identity, {len(time_confounded)} by the time trend, and "
            f"{len(unverifiable)} could not be checked."
        ),
        "why_this_matters": (
            "Pooling several wallets makes any feature that differs between "
            "wallets look predictive, because some wallets simply performed "
            "better. Only a correlation that holds within a wallet is "
            "evidence about a trade."
        ),
    }
