"""Interpretable baseline models, fitted strictly in-fold (F12, F13).

Deliberately simple: a constant baseline, a score threshold, ridge
regression for executable return, and logistic regression for tail
classification. Nothing more complex is justified at this sample size, and
a model that cannot beat the constant baseline is not evidence of a
signal.

Every fitted quantity — coefficients, feature means and standard
deviations, and the classification threshold — is computed on TRAINING
rows only and then applied unchanged to test rows. Standardising with
test-set statistics is a subtle and common leak, so the scaler is fitted
in-fold like everything else.
"""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass
from typing import Optional, List, Dict, Sequence, Tuple, Any

import numpy as np

INSUFFICIENT = "INSUFFICIENT_SAMPLE"

MIN_TRAIN = 30
MIN_TEST = 10
# Tail classification needs both classes present in training.
MIN_POSITIVE_CLASS = 5


@dataclass
class Scaler:
    """Standardiser fitted on training rows only."""

    means: List[float]
    stds: List[float]

    @classmethod
    def fit(cls, X: np.ndarray) -> "Scaler":
        means = X.mean(axis=0)
        stds = X.std(axis=0)
        # A constant column carries no information; leave it at zero rather
        # than dividing by zero.
        stds = np.where(stds < 1e-12, 1.0, stds)
        return cls(means=means.tolist(), stds=stds.tolist())

    def transform(self, X: np.ndarray) -> np.ndarray:
        return (X - np.array(self.means)) / np.array(self.stds)


def _matrix(
    rows: Sequence[dict], features: Sequence[str]
) -> Tuple[np.ndarray, List[int]]:
    """Rows with every requested feature present. Missing is never imputed.

    Imputing a missing feature with a mean would invent data, so rows with
    gaps are dropped and the count is reported.
    """
    keep, vecs = [], []
    for i, r in enumerate(rows):
        vals = [r["features"].get(f) for f in features]
        if any(v is None for v in vals):
            continue
        keep.append(i)
        vecs.append([float(v) for v in vals])
    if not vecs:
        return np.zeros((0, len(features))), []
    return np.array(vecs, dtype=float), keep


def constant_baseline(
    train_y: Sequence[float], test_y: Sequence[float]
) -> dict:
    """Predict the training mean for everything.

    This is the bar any model must clear. Reported as mean absolute error
    so it is comparable with the regressions below.
    """
    if len(train_y) < MIN_TRAIN or len(test_y) < MIN_TEST:
        return {
            "model": "constant_baseline",
            "status": INSUFFICIENT,
            "train_n": len(train_y),
            "test_n": len(test_y),
            "reason": (
                f"Needs {MIN_TRAIN} train and {MIN_TEST} test outcomes; "
                f"have {len(train_y)} and {len(test_y)}."
            ),
        }
    pred = sum(train_y) / len(train_y)
    errs = [abs(y - pred) for y in test_y]
    return {
        "model": "constant_baseline",
        "status": "OK",
        "train_n": len(train_y),
        "test_n": len(test_y),
        "prediction": round(pred, 4),
        "test_mae": round(sum(errs) / len(errs), 4),
        "test_mean_actual": round(sum(test_y) / len(test_y), 4),
    }


def score_threshold_model(
    train_rows: Sequence[dict],
    test_rows: Sequence[dict],
    feature: str = "overall_score",
) -> dict:
    """Pick the best threshold on TRAIN, then evaluate it on TEST.

    This is the interpretable stand-in for the production filter: does any
    cut-point on the wallet score separate good executable outcomes from
    bad ones out-of-sample?
    """
    def usable(rows):
        return [
            (r["features"].get(feature), r["target"].get("executable_return_pct"))
            for r in rows
            if r["features"].get(feature) is not None
            and r["target"].get("executable_return_pct") is not None
        ]

    tr, te = usable(train_rows), usable(test_rows)
    if len(tr) < MIN_TRAIN or len(te) < MIN_TEST:
        return {
            "model": "score_threshold",
            "feature": feature,
            "status": INSUFFICIENT,
            "train_n": len(tr),
            "test_n": len(te),
            "reason": (
                f"Needs {MIN_TRAIN} train and {MIN_TEST} test rows with both "
                f"{feature} and an executable outcome; have {len(tr)} and "
                f"{len(te)}."
            ),
        }

    candidates = sorted({round(x, 2) for x, _ in tr})
    best, best_mean = None, None
    for c in candidates:
        selected = [y for x, y in tr if x >= c]
        # A threshold that keeps almost nothing is overfitting to a handful.
        if len(selected) < max(5, int(0.1 * len(tr))):
            continue
        m = sum(selected) / len(selected)
        if best_mean is None or m > best_mean:
            best, best_mean = c, m

    if best is None:
        return {
            "model": "score_threshold",
            "feature": feature,
            "status": INSUFFICIENT,
            "train_n": len(tr),
            "test_n": len(te),
            "reason": "No threshold retained enough training rows to evaluate.",
        }

    test_sel = [y for x, y in te if x >= best]
    test_all_mean = sum(y for _, y in te) / len(te)
    return {
        "model": "score_threshold",
        "feature": feature,
        "status": "OK",
        "fitted_threshold": best,
        "train_n": len(tr),
        "test_n": len(te),
        "train_mean_selected": round(best_mean, 4),
        "test_selected_n": len(test_sel),
        "test_mean_selected": (
            round(sum(test_sel) / len(test_sel), 4) if test_sel else None
        ),
        "test_mean_all": round(test_all_mean, 4),
        "beats_copy_everything": (
            bool(test_sel) and sum(test_sel) / len(test_sel) > test_all_mean
        ),
        "note": (
            "Threshold chosen on training rows only, then applied to test "
            "rows unchanged."
        ),
    }


def ridge_regression(
    train_rows: Sequence[dict],
    test_rows: Sequence[dict],
    features: Sequence[str],
    alpha: float = 1.0,
) -> dict:
    """Ridge on executable return. Scaler and coefficients fitted in-fold."""
    Xtr, ktr = _matrix(train_rows, features)
    Xte, kte = _matrix(test_rows, features)
    ytr = np.array([
        train_rows[i]["target"]["executable_return_pct"] for i in ktr
        if train_rows[i]["target"].get("executable_return_pct") is not None
    ], dtype=float)
    ktr = [i for i in ktr
           if train_rows[i]["target"].get("executable_return_pct") is not None]
    Xtr, _ = _matrix([train_rows[i] for i in ktr], features)
    kte = [i for i in kte
           if test_rows[i]["target"].get("executable_return_pct") is not None]
    Xte, _ = _matrix([test_rows[i] for i in kte], features)
    yte = np.array([
        test_rows[i]["target"]["executable_return_pct"] for i in kte
    ], dtype=float)

    if len(ytr) < MIN_TRAIN or len(yte) < MIN_TEST:
        return {
            "model": "ridge_regression",
            "status": INSUFFICIENT,
            "train_n": int(len(ytr)),
            "test_n": int(len(yte)),
            "features": list(features),
            "reason": (
                f"Needs {MIN_TRAIN} train and {MIN_TEST} test rows with every "
                f"feature present and an executable outcome; have "
                f"{len(ytr)} and {len(yte)}. Missing features are never "
                f"imputed, so incomplete rows are dropped."
            ),
        }

    scaler = Scaler.fit(Xtr)
    Xs = scaler.transform(Xtr)
    Xs = np.hstack([np.ones((Xs.shape[0], 1)), Xs])
    n_features = Xs.shape[1]
    # Do not penalise the intercept.
    penalty = np.eye(n_features) * alpha
    penalty[0, 0] = 0.0
    coefs = np.linalg.solve(Xs.T @ Xs + penalty, Xs.T @ ytr)

    Xt = scaler.transform(Xte)
    Xt = np.hstack([np.ones((Xt.shape[0], 1)), Xt])
    pred = Xt @ coefs

    mae = float(np.mean(np.abs(yte - pred)))
    baseline = float(np.mean(np.abs(yte - np.mean(ytr))))
    return {
        "model": "ridge_regression",
        "status": "OK",
        "train_n": int(len(ytr)),
        "test_n": int(len(yte)),
        "features": list(features),
        "alpha": alpha,
        "intercept": round(float(coefs[0]), 4),
        "coefficients": {
            f: round(float(c), 4) for f, c in zip(features, coefs[1:])
        },
        "test_mae": round(mae, 4),
        "constant_baseline_mae": round(baseline, 4),
        "beats_constant_baseline": bool(mae < baseline),
        "note": (
            "Standardisation and coefficients were fitted on training rows "
            "only. Coefficients are on standardised features."
        ),
    }


def logistic_tail_classifier(
    train_rows: Sequence[dict],
    test_rows: Sequence[dict],
    features: Sequence[str],
    tail_key: str = "is_top_10pct",
    iterations: int = 300,
    lr: float = 0.1,
) -> dict:
    """Logistic regression for tail membership, fitted in-fold only."""
    def label(rows, idx):
        return [1.0 if rows[i]["target"].get(tail_key) else 0.0 for i in idx]

    Xtr, ktr = _matrix(train_rows, features)
    ktr = [i for i in ktr if train_rows[i]["target"].get(tail_key) is not None]
    Xtr, _ = _matrix([train_rows[i] for i in ktr], features)
    ytr = np.array(label(train_rows, ktr), dtype=float)

    Xte, kte = _matrix(test_rows, features)
    kte = [i for i in kte if test_rows[i]["target"].get(tail_key) is not None]
    Xte, _ = _matrix([test_rows[i] for i in kte], features)
    yte = np.array(label(test_rows, kte), dtype=float)

    positives = int(ytr.sum()) if len(ytr) else 0
    if len(ytr) < MIN_TRAIN or len(yte) < MIN_TEST or positives < MIN_POSITIVE_CLASS:
        return {
            "model": "logistic_tail_classifier",
            "target": tail_key,
            "status": INSUFFICIENT,
            "train_n": int(len(ytr)),
            "test_n": int(len(yte)),
            "train_positives": positives,
            "features": list(features),
            "reason": (
                f"Needs {MIN_TRAIN} train rows, {MIN_TEST} test rows and at "
                f"least {MIN_POSITIVE_CLASS} training tail examples; have "
                f"{len(ytr)}, {len(yte)} and {positives}."
            ),
        }

    scaler = Scaler.fit(Xtr)
    Xs = np.hstack([np.ones((Xtr.shape[0], 1)), scaler.transform(Xtr)])
    w = np.zeros(Xs.shape[1])
    for _ in range(iterations):
        z = Xs @ w
        p = 1.0 / (1.0 + np.exp(-np.clip(z, -30, 30)))
        grad = Xs.T @ (p - ytr) / len(ytr)
        w -= lr * grad

    Xt = np.hstack([np.ones((Xte.shape[0], 1)), scaler.transform(Xte)])
    pt = 1.0 / (1.0 + np.exp(-np.clip(Xt @ w, -30, 30)))
    pred = (pt >= 0.5).astype(float)

    tp = float(((pred == 1) & (yte == 1)).sum())
    fp = float(((pred == 1) & (yte == 0)).sum())
    fn = float(((pred == 0) & (yte == 1)).sum())
    base_rate = float(yte.mean())

    return {
        "model": "logistic_tail_classifier",
        "target": tail_key,
        "status": "OK",
        "train_n": int(len(ytr)),
        "test_n": int(len(yte)),
        "train_positives": positives,
        "test_positives": int(yte.sum()),
        "features": list(features),
        "coefficients": {
            f: round(float(c), 4) for f, c in zip(features, w[1:])
        },
        "precision": round(tp / (tp + fp), 4) if (tp + fp) else None,
        "recall": round(tp / (tp + fn), 4) if (tp + fn) else None,
        "test_base_rate": round(base_rate, 4),
        "beats_base_rate": (
            bool(tp / (tp + fp) > base_rate) if (tp + fp) else None
        ),
        "note": (
            "Scaler, coefficients and the 0.5 cut-point were all fitted on "
            "training rows. Precision must beat the test base rate to mean "
            "anything."
        ),
    }
