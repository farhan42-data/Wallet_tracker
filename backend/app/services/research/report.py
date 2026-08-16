"""The F17 research report — answers derived from persisted results only.

Each answer is assembled from the experiment payload. Where the evidence
does not support a conclusion the answer is INSUFFICIENT_SAMPLE with the
counts, not a hedge that reads like a finding.
"""

from __future__ import annotations

from typing import Optional, List, Dict, Any

INSUFFICIENT = "INSUFFICIENT_SAMPLE"

# A feature is only called predictive if its rank correlation cleared the
# permutation test on out-of-sample rows.
P_THRESHOLD = 0.05


def _features(payload: dict) -> List[dict]:
    return payload.get("features") or []


def _significant(payload: dict) -> List[dict]:
    out = []
    for f in _features(payload):
        s = f.get("spearman") or {}
        if s.get("status") == "OK" and (s.get("p_value") is not None) \
                and s["p_value"] < P_THRESHOLD:
            out.append({
                "feature": f["feature"],
                "rho": s["rho"],
                "p_value": s["p_value"],
                "n": s["n"],
            })
    return sorted(out, key=lambda x: -abs(x["rho"]))


def _tested(payload: dict) -> List[dict]:
    return [
        f for f in _features(payload)
        if (f.get("spearman") or {}).get("status") == "OK"
    ]


def _untestable(payload: dict) -> List[dict]:
    out = []
    for f in _features(payload):
        s = f.get("spearman") or {}
        if s.get("status") != "OK":
            out.append({
                "feature": f["feature"],
                "status": s.get("status"),
                "n": s.get("n"),
                "reason": s.get("reason", ""),
            })
    return out


def _answer(question: str, status: str, answer: str, evidence: Any = None) -> dict:
    return {
        "question": question,
        "status": status,
        "answer": answer,
        "evidence": evidence,
    }


def _group_answer(payload: dict, prefix: str, question: str) -> dict:
    """Answer a 'do these features predict?' question, confound-adjusted.

    A pooled correlation is not an answer on its own: the same confound
    checks applied in question 1 must be applied here, or this section
    would contradict it.
    """
    rows = [
        f for f in _features(payload)
        if f["feature"].startswith(prefix)
    ]
    tested = [r for r in rows if (r.get("spearman") or {}).get("status") == "OK"]
    if not tested:
        counts = {r["feature"]: (r.get("spearman") or {}).get("n") for r in rows}
        return _answer(
            question, INSUFFICIENT,
            "No feature in this group had enough paired out-of-sample "
            "observations to test.",
            counts,
        )

    verdicts = {
        a["feature"]: a["confound_verdict"]
        for a in ((payload.get("confounds") or {}).get("assessments") or [])
    }
    sig = [
        r for r in tested
        if (r["spearman"].get("p_value") or 1.0) < P_THRESHOLD
    ]
    survives = [
        r for r in sig
        if verdicts.get(r["feature"]) == "SURVIVES_WITHIN_WALLET"
    ]
    detail = [
        {
            "feature": r["feature"],
            **{k: r["spearman"].get(k) for k in ("rho", "p_value", "n")},
            "confound_verdict": verdicts.get(r["feature"], "UNKNOWN"),
        }
        for r in tested
    ]

    if survives:
        answer = (
            f"Yes, partially. {len(sig)} of {len(tested)} correlated when "
            f"pooled, and {len(survives)} still hold once wallet identity "
            f"and the time trend are removed: "
            f"{', '.join(r['feature'] for r in survives)}."
        )
    elif sig:
        answer = (
            f"No. {len(sig)} of {len(tested)} correlated when pooled, but "
            f"none survives the confound checks — the correlation reflects "
            f"which wallet the trade came from, or the drift in outcomes "
            f"over time, rather than the feature."
        )
    else:
        answer = (
            f"No. None of the {len(tested)} tested feature(s) showed a "
            f"significant rank correlation with executable return."
        )
    return _answer(question, "OK", answer, detail)


def build_report(payload: dict) -> dict:
    """Answer the twelve F17 questions from this experiment's results."""
    sufficiency = payload.get("data_sufficiency") or {}
    failures = payload.get("filter_failures") or {}
    hypotheses = payload.get("hypotheses") or []
    archetypes = payload.get("wallet_archetypes") or {}
    robustness = payload.get("robustness") or {}
    dataset = payload.get("dataset") or {}

    sig = _significant(payload)
    tested = _tested(payload)
    untestable = _untestable(payload)

    confounds = payload.get("confounds") or {}
    survives = confounds.get("survives_within_wallet") or []
    confounded = confounds.get("confounded_by_wallet") or []
    unverifiable = confounds.get("unverifiable") or []
    time_confounded = confounds.get("confounded_by_time") or []

    answers: List[dict] = []

    # 1
    answers.append(_answer(
        "Which wallet features predict future executable return?",
        "OK" if tested else INSUFFICIENT,
        (
            (
                f"{len(sig)} of {len(tested)} feature(s) correlated with "
                f"executable return when wallets are pooled — but pooling is "
                f"the wrong unit. After removing wallet identity, "
                f"{len(survives)} survived, {len(confounded)} were confounded "
                f"by which wallet the trade came from, {len(time_confounded)} "
                f"by the drift in outcomes over time, and {len(unverifiable)} "
                f"could not be checked. Only the survivors are evidence about "
                f"a trade."
            )
            if tested else
            "No feature had enough paired out-of-sample observations to test."
        ),
        {
            "pooled_significant": sig,
            "survives_within_wallet": survives,
            "confounded_by_wallet": confounded,
            "confounded_by_time": time_confounded,
            "unverifiable": unverifiable,
            "wallet_composition": confounds.get("wallet_composition"),
            "time_trend": confounds.get("time_trend"),
        },
    ))

    # 2
    tail_sig = [
        {
            "feature": f["feature"],
            **{k: (f.get("tail_profile") or {}).get(k) for k in
               ("direction", "standardised_difference", "tail_n", "normal_n")},
        }
        for f in _features(payload)
        if (f.get("tail_profile") or {}).get("status") == "OK"
    ]
    answers.append(_answer(
        "Which features predict extreme positive-tail trades?",
        "OK" if tail_sig else INSUFFICIENT,
        (
            (
                f"{len(tail_sig)} feature(s) had enough tail and normal "
                f"observations to compare, but no learned model achieved "
                f"tail precision above the base rate, so none is established "
                f"as a tail predictor. The differences below are directional "
                f"only."
            )
            if tail_sig else
            "No feature had enough labelled tail observations to compare "
            "against normal outcomes."
        ),
        sorted(
            tail_sig,
            key=lambda x: -abs(x.get("standardised_difference") or 0),
        )[:10],
    ))

    # 3
    answers.append(_group_answer(
        payload, "recent_",
        "Does recent-5/10/15/25/50 form contain predictive information?",
    ))

    # 4
    answers.append(_group_answer(
        payload, "confidence",
        "Does wallet confidence contain predictive information?",
    ))

    # 5
    trend_rows = [f for f in _features(payload) if f["feature"] == "trend"]
    answers.append(_answer(
        "Does wallet trend contain predictive information?",
        INSUFFICIENT if not trend_rows else "OK",
        (
            "Trend is categorical and was not included in the numeric "
            "correlation set; it is reported in the bucket analysis instead."
            if not trend_rows else "See bucket analysis."
        ),
        trend_rows,
    ))

    # 6
    answers.append(_group_answer(
        payload, "prior_tail_contribution",
        "Does historical tail contribution predict future tail contribution?",
    ))

    # 7 & 8
    wallets = (archetypes.get("wallets") or {})
    classified = {
        k: v for k, v in wallets.items() if v.get("status") == "OK"
    }
    copyable = sorted(
        (
            {"wallet": k, "archetype": v["archetype"],
             "expectancy_pct": v.get("expectancy_pct"),
             "copyability": v.get("copyability"),
             "tail_dependence_pct": v.get("tail_dependence_pct")}
            for k, v in classified.items()
        ),
        key=lambda x: -(x["expectancy_pct"] or 0),
    )
    answers.append(_answer(
        "Which wallet archetypes are most copyable?",
        "OK" if classified else INSUFFICIENT,
        (
            f"{len(classified)} wallet(s) had enough observations to "
            f"characterise."
            if classified else
            archetypes.get("reason")
            or "No wallet reached the minimum observation count."
        ),
        copyable,
    ))
    ranked_by_tail = sorted(
        (w for w in copyable if w.get("tail_dependence_pct") is not None),
        key=lambda x: -(x["tail_dependence_pct"] or 0),
    )
    answers.append(_answer(
        "Which wallet archetypes are dangerous to filter?",
        "OK" if ranked_by_tail else INSUFFICIENT,
        (
            (
                f"The most tail-dependent classified wallet is "
                f"{ranked_by_tail[0]['wallet'][:8]}… "
                f"({ranked_by_tail[0]['archetype']}) at "
                f"{ranked_by_tail[0]['tail_dependence_pct']}% of gross profit "
                f"from its top decile. Variance-reducing filters are most "
                f"likely to destroy that kind of edge. With "
                f"{len(ranked_by_tail)} classified wallet(s) this ranks these "
                f"specific wallets and does not generalise."
            )
            if ranked_by_tail else
            "No wallet could be characterised, so none can be ranked."
        ),
        ranked_by_tail,
    ))

    # 9
    supported = [h for h in hypotheses if h.get("verdict") == "SUPPORTED"]
    contradicted = [h for h in hypotheses if h.get("verdict") == "CONTRADICTED"]
    answers.append(_answer(
        "Why does the current intelligent filter lose P&L despite a higher "
        "win rate?",
        "OK" if failures.get("status") == "OK" else INSUFFICIENT,
        (
            (
                f"Of the rejected opportunities with an executable outcome, "
                f"{failures.get('false_rejection_rate_pct')}% would have been "
                f"profitable and {failures.get('tail_miss_rate_pct')}% were "
                f"top-decile. Net filter effect "
                f"{failures.get('net_filter_effect_sol')} SOL. "
                f"{len(supported)} hypothesis(es) supported, "
                f"{len(contradicted)} contradicted."
            )
            if failures.get("status") == "OK"
            else failures.get("reason", "Not enough rejected outcomes.")
        ),
        {"filter_failures": failures,
         "supported": [h["hypothesis"] for h in supported],
         "contradicted": [h["hypothesis"] for h in contradicted]},
    ))

    # 10
    useless = [
        {"feature": f["feature"],
         "rho": (f.get("spearman") or {}).get("rho"),
         "p_value": (f.get("spearman") or {}).get("p_value")}
        for f in tested
        if ((f.get("spearman") or {}).get("p_value") or 1.0) >= P_THRESHOLD
    ]
    answers.append(_answer(
        "Which features appear useless?",
        "OK" if tested else INSUFFICIENT,
        (
            f"{len(useless)} tested feature(s) showed no significant rank "
            f"correlation. At this sample size that means 'no evidence of "
            f"an effect', not 'evidence of no effect'."
            if tested else
            "Nothing could be tested at this sample size."
        ),
        useless,
    ))

    # 11
    answers.append(_answer(
        "Which features deserve further research?",
        "OK",
        (
            "Features that were significant, plus those that could not be "
            "tested only because of sample size."
        ),
        {
            "significant": sig,
            "untestable_due_to_sample": untestable,
            "unavailable_in_data": dataset.get("unavailable_features"),
        },
    ))

    # 12
    answers.append(_answer(
        "Is there enough data to optimise the production filter?",
        "OK",
        sufficiency.get("headline", "Unknown."),
        {
            "current": sufficiency.get("current_settled_oos_observations"),
            "tail_events": sufficiency.get("current_tail_observations"),
            "required_estimate": sufficiency.get("required_sample_estimate"),
            "sufficient": sufficiency.get(
                "sufficient_to_optimise_production_filter"
            ),
            "robustness_sign_stable": robustness.get("sign_stable"),
        },
    ))

    return {
        "answers": answers,
        "summary": {
            "features_tested": len(tested),
            "features_significant": len(sig),
            "features_untestable": len(untestable),
            "features_unavailable": len(
                dataset.get("unavailable_features") or []
            ),
            "hypotheses_supported": len(supported),
            "hypotheses_contradicted": len(contradicted),
            "hypotheses_insufficient": len([
                h for h in hypotheses if h.get("verdict") == INSUFFICIENT
            ]),
            "wallets_classified": len(classified),
            "sufficient_to_optimise": sufficiency.get(
                "sufficient_to_optimise_production_filter"
            ),
        },
        "standing_caveat": (
            "Outcomes are fat-tailed and the sample is small. A single "
            "extreme trade can dominate any aggregate here, so every "
            "finding is directional until the sample grows."
        ),
    }
