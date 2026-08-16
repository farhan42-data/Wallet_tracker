"""Filter-failure diagnosis and FILTER_HURT hypotheses (F9, F10).

Diagnosis only. Nothing here changes a threshold; it establishes what the
current filter actually does to the opportunities it rejects, and tests
the candidate explanations for a high win rate coinciding with a low total
return.
"""

from __future__ import annotations

import statistics
from typing import Optional, List, Dict, Sequence, Any

INSUFFICIENT = "INSUFFICIENT_SAMPLE"

FILTER_CORRECT = "FILTER_CORRECT"
FILTER_WRONG = "FILTER_WRONG"
TAIL_MISS = "TAIL_MISS"
NOT_EVALUABLE = "NOT_EVALUABLE"

MIN_DIAGNOSIS_N = 10


def classify_rejections(rows: Sequence[dict]) -> dict:
    """What actually happened to the trades the filter declined (F9).

    Each row needs `copied` (the filter's decision) and the executable
    outcome the opportunity would have produced.
    """
    correct, wrong, tail_missed, unevaluable = [], [], [], []
    copied_rows = []

    for r in rows:
        target = r.get("target", {})
        pnl = target.get("executable_pnl_sol")
        copied = r.get("copied")

        if copied:
            copied_rows.append(r)
            continue
        if pnl is None:
            unevaluable.append(r)
            continue
        if target.get("is_top_10pct"):
            tail_missed.append(r)
            wrong.append(r)
        elif pnl > 0:
            wrong.append(r)
        else:
            correct.append(r)

    rejected_evaluable = len(correct) + len(wrong)
    if rejected_evaluable < MIN_DIAGNOSIS_N:
        return {
            "status": INSUFFICIENT,
            "rejected_evaluable": rejected_evaluable,
            "required": MIN_DIAGNOSIS_N,
            "reason": (
                f"Only {rejected_evaluable} rejected opportunity(ies) have "
                f"an executable outcome; at least {MIN_DIAGNOSIS_N} are "
                f"needed to estimate rejection quality."
            ),
        }

    pnl_forgone = sum(
        r["target"]["executable_pnl_sol"] for r in wrong
    )
    pnl_avoided = sum(
        -r["target"]["executable_pnl_sol"] for r in correct
    )
    tail_pnl_forgone = sum(
        r["target"]["executable_pnl_sol"] for r in tail_missed
    )

    return {
        "status": "OK",
        "copied": len(copied_rows),
        "rejected_total": rejected_evaluable + len(unevaluable),
        "rejected_evaluable": rejected_evaluable,
        "rejected_not_evaluable": len(unevaluable),
        "filter_correct": len(correct),
        "filter_wrong": len(wrong),
        "tail_misses": len(tail_missed),
        "correct_rejection_rate_pct": round(
            len(correct) / rejected_evaluable * 100.0, 2
        ),
        "false_rejection_rate_pct": round(
            len(wrong) / rejected_evaluable * 100.0, 2
        ),
        "tail_miss_rate_pct": round(
            len(tail_missed) / rejected_evaluable * 100.0, 2
        ),
        "pnl_forgone_sol": round(pnl_forgone, 6),
        "pnl_avoided_sol": round(pnl_avoided, 6),
        "tail_pnl_forgone_sol": round(tail_pnl_forgone, 6),
        "net_filter_effect_sol": round(pnl_avoided - pnl_forgone, 6),
        "interpretation": (
            "net_filter_effect_sol is the P&L the filter saved minus the "
            "P&L it gave up. Negative means rejecting cost more than it "
            "protected."
        ),
    }


def _median(values: Sequence[float]) -> Optional[float]:
    vals = [v for v in values if v is not None]
    return round(statistics.median(vals), 4) if vals else None


def test_filter_hurt_hypotheses(rows: Sequence[dict]) -> List[dict]:
    """Evidence for and against each candidate explanation (F10).

    Each hypothesis returns a verdict of SUPPORTED, CONTRADICTED or
    INSUFFICIENT_SAMPLE with the numbers behind it. None is assumed true.
    """
    copied = [r for r in rows if r.get("copied")]
    rejected = [
        r for r in rows
        if not r.get("copied")
        and r.get("target", {}).get("executable_return_pct") is not None
    ]
    evaluable = [
        r for r in rows
        if r.get("target", {}).get("executable_return_pct") is not None
    ]

    results: List[dict] = []

    def add(key: str, statement: str, verdict: str, evidence: dict,
            reason: str = "") -> None:
        results.append({
            "hypothesis": key,
            "statement": statement,
            "verdict": verdict,
            "evidence": evidence,
            "reason": reason,
        })

    # ── H1: the filter removes large winners ──
    if len(copied) >= 3 and len(rejected) >= MIN_DIAGNOSIS_N:
        copied_max = max(
            r["target"]["executable_return_pct"] for r in copied
        )
        rejected_max = max(
            r["target"]["executable_return_pct"] for r in rejected
        )
        add(
            "H1_removes_large_winners",
            "The filter rejects the largest winners.",
            "SUPPORTED" if rejected_max > copied_max else "CONTRADICTED",
            {
                "best_copied_return_pct": round(copied_max, 4),
                "best_rejected_return_pct": round(rejected_max, 4),
                "copied_n": len(copied),
                "rejected_n": len(rejected),
            },
            "Compares the single best outcome on each side.",
        )
    else:
        add("H1_removes_large_winners",
            "The filter rejects the largest winners.",
            INSUFFICIENT,
            {"copied_n": len(copied), "rejected_n": len(rejected)},
            "Needs at least 3 copied and 10 rejected evaluable outcomes.")

    # ── H2: it favours small frequent winners ──
    if len(copied) >= MIN_DIAGNOSIS_N:
        c_returns = [r["target"]["executable_return_pct"] for r in copied]
        wins = [v for v in c_returns if v > 0]
        add(
            "H2_favours_small_frequent_winners",
            "Copied trades win often but small.",
            "SUPPORTED" if (
                len(wins) / len(c_returns) > 0.6
                and statistics.median(c_returns) < 20.0
            ) else "CONTRADICTED",
            {
                "copied_win_rate_pct": round(
                    len(wins) / len(c_returns) * 100.0, 2
                ),
                "copied_median_return_pct": _median(c_returns),
                "copied_mean_return_pct": round(
                    sum(c_returns) / len(c_returns), 4
                ),
                "n": len(c_returns),
            },
        )
    else:
        add("H2_favours_small_frequent_winners",
            "Copied trades win often but small.",
            INSUFFICIENT, {"copied_n": len(copied)},
            f"Needs at least {MIN_DIAGNOSIS_N} copied outcomes.")

    # ── H3: it penalises high-variance wallets ──
    by_wallet: Dict[str, List[dict]] = {}
    for r in evaluable:
        by_wallet.setdefault(r["wallet_address"], []).append(r)
    variance_rows = []
    for addr, rs in by_wallet.items():
        rets = [x["target"]["executable_return_pct"] for x in rs]
        if len(rets) < 5:
            continue
        variance_rows.append({
            "wallet": addr,
            "stdev": round(statistics.pstdev(rets), 4),
            "copy_rate_pct": round(
                sum(1 for x in rs if x.get("copied")) / len(rs) * 100.0, 2
            ),
            "n": len(rets),
        })
    if len(variance_rows) >= 2:
        variance_rows.sort(key=lambda x: x["stdev"])
        low, high = variance_rows[0], variance_rows[-1]
        add(
            "H3_penalises_high_variance_wallets",
            "Higher-variance wallets get copied less.",
            "SUPPORTED" if high["copy_rate_pct"] < low["copy_rate_pct"]
            else "CONTRADICTED",
            {"lowest_variance_wallet": low, "highest_variance_wallet": high,
             "wallets_compared": len(variance_rows)},
            "Only two wallets qualify, so this is indicative, not conclusive."
            if len(variance_rows) == 2 else "",
        )
    else:
        add("H3_penalises_high_variance_wallets",
            "Higher-variance wallets get copied less.",
            INSUFFICIENT, {"wallets_with_5plus_outcomes": len(variance_rows)},
            "Needs at least 2 wallets with 5+ evaluable outcomes.")

    # ── H4: the recent-form penalty removes tail hunters ──
    tail_rows = [
        r for r in evaluable if r["target"].get("is_top_10pct") is True
    ]
    if len(tail_rows) >= 5:
        forms = [
            r["features"].get("recent_form") for r in tail_rows
            if r["features"].get("recent_form") is not None
        ]
        all_forms = [
            r["features"].get("recent_form") for r in evaluable
            if r["features"].get("recent_form") is not None
        ]
        if forms and all_forms:
            add(
                "H4_recent_form_penalty_removes_tail_hunters",
                "Tail trades come from wallets with weak recent form.",
                "SUPPORTED" if statistics.median(forms) < statistics.median(
                    all_forms
                ) else "CONTRADICTED",
                {
                    "tail_median_recent_form": _median(forms),
                    "overall_median_recent_form": _median(all_forms),
                    "tail_n": len(forms),
                },
            )
        else:
            add("H4_recent_form_penalty_removes_tail_hunters",
                "Tail trades come from wallets with weak recent form.",
                INSUFFICIENT, {"tail_n": len(tail_rows)},
                "recent_form is null across the tail sample.")
    else:
        add("H4_recent_form_penalty_removes_tail_hunters",
            "Tail trades come from wallets with weak recent form.",
            INSUFFICIENT, {"tail_n": len(tail_rows)},
            "Needs at least 5 labelled tail observations.")

    # ── H5: survivorship adjustment removes useful wallets ──
    pen = [
        (r["features"].get("survivorship_penalty"),
         r["target"]["executable_return_pct"])
        for r in evaluable
        if r["features"].get("survivorship_penalty") is not None
    ]
    if len(pen) >= MIN_DIAGNOSIS_N and len({p for p, _ in pen}) > 1:
        hi = [y for p, y in pen if p > statistics.median([p for p, _ in pen])]
        lo = [y for p, y in pen if p <= statistics.median([p for p, _ in pen])]
        add(
            "H5_survivorship_adjustment_removes_useful_wallets",
            "Heavily survivorship-penalised wallets still produce good "
            "executable outcomes.",
            "SUPPORTED" if (hi and lo and _median(hi) > _median(lo))
            else "CONTRADICTED",
            {"high_penalty_median_return": _median(hi),
             "low_penalty_median_return": _median(lo),
             "n": len(pen)},
        )
    else:
        add("H5_survivorship_adjustment_removes_useful_wallets",
            "Heavily survivorship-penalised wallets still produce good "
            "executable outcomes.",
            INSUFFICIENT,
            {"n": len(pen),
             "distinct_penalty_values": len({p for p, _ in pen})},
            "Needs variation in the survivorship penalty across the sample.")

    # ── H6: confidence shrinkage suppresses new wallets ──
    conf = [
        (r["features"].get("confidence"), bool(r.get("copied")))
        for r in rows if r["features"].get("confidence") is not None
    ]
    if len(conf) >= MIN_DIAGNOSIS_N:
        cop = [c for c, k in conf if k]
        rej = [c for c, k in conf if not k]
        add(
            "H6_confidence_shrinkage_suppresses_new_wallets",
            "Copied trades come from higher-confidence snapshots.",
            "SUPPORTED" if (cop and rej and _median(cop) > _median(rej))
            else ("CONTRADICTED" if cop and rej else INSUFFICIENT),
            {"copied_median_confidence": _median(cop),
             "rejected_median_confidence": _median(rej),
             "copied_n": len(cop), "rejected_n": len(rej)},
        )
    else:
        add("H6_confidence_shrinkage_suppresses_new_wallets",
            "Copied trades come from higher-confidence snapshots.",
            INSUFFICIENT, {"n": len(conf)})

    # ── H7: score thresholds are too conservative ──
    if len(evaluable) >= MIN_DIAGNOSIS_N:
        copy_rate = sum(1 for r in rows if r.get("copied")) / max(len(rows), 1)
        profitable_rejected = sum(
            1 for r in rejected if r["target"]["executable_pnl_sol"] is not None
            and r["target"]["executable_pnl_sol"] > 0
        )
        add(
            "H7_thresholds_too_conservative",
            "The filter declines most opportunities, including profitable "
            "ones.",
            "SUPPORTED" if (copy_rate < 0.25 and profitable_rejected > 0)
            else "CONTRADICTED",
            {"copy_rate_pct": round(copy_rate * 100.0, 2),
             "profitable_rejected": profitable_rejected,
             "rejected_evaluable": len(rejected)},
        )
    else:
        add("H7_thresholds_too_conservative",
            "The filter declines most opportunities, including profitable "
            "ones.",
            INSUFFICIENT, {"n": len(evaluable)})

    # ── H8: execution cost interacts with holding behaviour ──
    drag = [
        (r["target"].get("execution_drag_pct"),
         r["features"].get("prior_median_hold_seconds"))
        for r in evaluable
    ]
    drag = [(d, h) for d, h in drag if d is not None and h is not None]
    if len(drag) >= MIN_DIAGNOSIS_N:
        med_hold = statistics.median([h for _, h in drag])
        short = [d for d, h in drag if h <= med_hold]
        long_ = [d for d, h in drag if h > med_hold]
        add(
            "H8_execution_cost_interacts_with_holding_behaviour",
            "Short-holding wallets suffer more execution drag.",
            "SUPPORTED" if (short and long_ and _median(short) > _median(long_))
            else "CONTRADICTED",
            {"short_hold_median_drag_pct": _median(short),
             "long_hold_median_drag_pct": _median(long_),
             "n": len(drag)},
        )
    else:
        add("H8_execution_cost_interacts_with_holding_behaviour",
            "Short-holding wallets suffer more execution drag.",
            INSUFFICIENT, {"n": len(drag)})

    # ── H9: filtering works for some wallet types and not others ──
    per_wallet = []
    for addr, rs in by_wallet.items():
        cop = [r for r in rs if r.get("copied")]
        if len(rs) < 5:
            continue
        per_wallet.append({
            "wallet": addr,
            "n": len(rs),
            "copied": len(cop),
            "all_median_return_pct": _median(
                [r["target"]["executable_return_pct"] for r in rs]
            ),
            "copied_median_return_pct": _median(
                [r["target"]["executable_return_pct"] for r in cop]
            ) if cop else None,
        })
    if len(per_wallet) >= 2:
        directions = {
            (w["copied_median_return_pct"] or 0) > (w["all_median_return_pct"] or 0)
            for w in per_wallet if w["copied_median_return_pct"] is not None
        }
        add(
            "H9_filter_value_depends_on_wallet_type",
            "Filtering helps for some wallets and hurts for others.",
            "SUPPORTED" if len(directions) > 1 else "CONTRADICTED",
            {"per_wallet": per_wallet},
        )
    else:
        add("H9_filter_value_depends_on_wallet_type",
            "Filtering helps for some wallets and hurts for others.",
            INSUFFICIENT, {"wallets_with_5plus": len(per_wallet)})

    return results
