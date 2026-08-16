"""Walk-forward splits with purging and embargo (E1-E4).

Three distinct leakage channels are closed here:

1. **Temporal** — training data must lie strictly before test data.
2. **Overlapping labels** — a trade entered before a boundary but exited
   after it carries information from both sides. Such trades are PURGED.
3. **Serial correlation** — observations immediately after the training
   window still correlate with it, so an EMBARGO gap is inserted before
   the test window begins.

Wallet-level holdout (E4) is separate and orthogonal: entire wallets are
withheld so the strategy can be evaluated on wallets it has never seen.

Nothing here fits parameters or touches production scoring — this module
only decides which observations are admissible where.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional, List, Dict, Sequence, Tuple

# Why an observation was excluded — always recorded, never silent.
PURGE_OVERLAPS_BOUNDARY = "OVERLAPS_TRAIN_TEST_BOUNDARY"
PURGE_UNKNOWN_EXIT = "EXIT_TIME_UNKNOWN"
EMBARGO_EXCLUDED = "INSIDE_EMBARGO_WINDOW"


@dataclass
class Observation:
    """One labelled trade. `exit_time` is when its outcome became known."""

    trade_id: str
    wallet_address: str
    entry_time: datetime
    exit_time: Optional[datetime]
    token_address: str = ""

    @property
    def label_known_at(self) -> Optional[datetime]:
        """The instant this observation's outcome became usable."""
        return self.exit_time


@dataclass
class FoldExclusion:
    trade_id: str
    reason: str
    detail: str

    def as_dict(self) -> dict:
        return {"trade_id": self.trade_id, "reason": self.reason, "detail": self.detail}


@dataclass
class Fold:
    """One walk-forward fold with fully recorded boundaries (E1)."""

    index: int
    train_start: datetime
    train_end: datetime
    embargo_start: datetime
    embargo_end: datetime
    test_start: datetime
    test_end: datetime

    # Embargo provenance, per fold — this fold's barrier was derived only
    # from information available before its own test window.
    embargo_seconds: float = 0.0
    embargo_source: str = ""
    embargo_training_cutoff: Optional[datetime] = None

    train_ids: List[str] = field(default_factory=list)
    test_ids: List[str] = field(default_factory=list)
    train_wallets: List[str] = field(default_factory=list)
    test_wallets: List[str] = field(default_factory=list)
    exclusions: List[FoldExclusion] = field(default_factory=list)

    @property
    def purged_count(self) -> int:
        return sum(
            1 for e in self.exclusions
            if e.reason in (PURGE_OVERLAPS_BOUNDARY, PURGE_UNKNOWN_EXIT)
        )

    @property
    def embargoed_count(self) -> int:
        return sum(1 for e in self.exclusions if e.reason == EMBARGO_EXCLUDED)

    def as_dict(self) -> dict:
        return {
            "index": self.index,
            "train_start": self.train_start.isoformat(),
            "train_end": self.train_end.isoformat(),
            "embargo_start": self.embargo_start.isoformat(),
            "embargo_end": self.embargo_end.isoformat(),
            "embargo_duration_seconds": (
                self.embargo_end - self.embargo_start
            ).total_seconds(),
            "embargo_seconds": self.embargo_seconds,
            "embargo_source": self.embargo_source,
            "embargo_training_cutoff": (
                self.embargo_training_cutoff.isoformat()
                if self.embargo_training_cutoff else None
            ),
            "test_start": self.test_start.isoformat(),
            "test_end": self.test_end.isoformat(),
            "train_trades": len(self.train_ids),
            "test_trades": len(self.test_ids),
            "train_wallets": sorted(self.train_wallets),
            "test_wallets": sorted(self.test_wallets),
            "purged_trade_count": self.purged_count,
            "embargoed_trade_count": self.embargoed_count,
            "exclusions": [e.as_dict() for e in self.exclusions],
        }


@dataclass
class SplitConfig:
    """Fold geometry and leakage settings (E1, E3)."""

    n_folds: int = 4
    # Fraction of the usable span each test window covers.
    test_fraction: float = 0.2
    # Embargo is derived from the strategy's own holding horizon rather
    # than hardcoded (E3). This multiplies the observed median hold.
    embargo_hold_multiple: float = 1.0
    embargo_seconds_override: Optional[float] = None
    min_train_observations: int = 20
    min_test_observations: int = 10
    # Wallet-level holdout (E4).
    holdout_wallets: List[str] = field(default_factory=list)
    # Pinning the span makes fold geometry ABSOLUTE. Without this the
    # boundaries are derived from the observed data range, so appending
    # future observations silently shifts every earlier fold — which would
    # mean a completed fold's result could change retroactively.
    span_start: Optional[datetime] = None
    span_end: Optional[datetime] = None
    # How fold boundaries are spaced.
    #   "TIME"        — equal calendar duration per fold.
    #   "OBSERVATION" — equal observation COUNT per fold.
    # Trading activity is bursty: this dataset has an eight-month gap with
    # no trades at all. Equal-time folds drop their boundaries inside such
    # a gap and produce empty test windows, so the default spaces folds by
    # observation count. Boundaries are still timestamps and the temporal
    # ordering, purge and embargo rules are identical either way.
    fold_spacing: str = "OBSERVATION"

    def as_dict(self) -> dict:
        return {
            "n_folds": self.n_folds,
            "test_fraction": self.test_fraction,
            "embargo_hold_multiple": self.embargo_hold_multiple,
            "embargo_seconds_override": self.embargo_seconds_override,
            "min_train_observations": self.min_train_observations,
            "min_test_observations": self.min_test_observations,
            "holdout_wallets": sorted(self.holdout_wallets),
            "span_start": self.span_start.isoformat() if self.span_start else None,
            "span_end": self.span_end.isoformat() if self.span_end else None,
            "fold_spacing": self.fold_spacing,
        }


def derive_embargo_seconds(
    observations: Sequence[Observation],
    cfg: SplitConfig,
    as_of: Optional[datetime] = None,
) -> Tuple[float, str]:
    """Embargo length from the strategy's own information horizon (E3).

    Returns (seconds, rationale). Not an arbitrary constant: it is the
    median holding period times a configurable multiple, because that is
    how long a position's outcome remains entangled with its entry.

    `as_of` makes the derivation POINT-IN-TIME. Only observations whose
    outcome was already known at that instant contribute. Without it the
    median would be computed over the whole dataset — including trades
    that had not happened yet when the fold was evaluated — which would
    let the future set the width of the barrier protecting the past.
    """
    if cfg.embargo_seconds_override is not None:
        return (
            float(cfg.embargo_seconds_override),
            "Explicit override supplied in the configuration.",
        )

    usable = [
        o for o in observations
        if o.exit_time and o.entry_time and o.exit_time >= o.entry_time
        # A holding period is only observable once the position has closed.
        and (as_of is None or o.exit_time <= as_of)
    ]
    holds = [(o.exit_time - o.entry_time).total_seconds() for o in usable]
    if not holds:
        return (
            0.0,
            "No holding period had completed by "
            + (as_of.isoformat() if as_of else "this point")
            + "; embargo is 0 and this fold's isolation is therefore "
            "unverified.",
        )

    holds.sort()
    median = holds[len(holds) // 2]
    seconds = median * cfg.embargo_hold_multiple
    scope = (
        f"the {len(holds)} holding period(s) closed on or before "
        f"{as_of.isoformat()}" if as_of
        else f"all {len(holds)} observed holding period(s)"
    )
    return (
        seconds,
        f"Median of {scope} is {median:.0f}s × {cfg.embargo_hold_multiple} "
        f"= {seconds:.0f}s. Derived from the data, not hardcoded.",
    )


def build_walk_forward_folds(
    observations: Sequence[Observation],
    cfg: Optional[SplitConfig] = None,
) -> Tuple[List[Fold], dict]:
    """Rolling, strictly-ordered folds with purge + embargo applied.

    Returns (folds, diagnostics). Training always precedes testing; no
    observation appears in both sides of a boundary.
    """
    cfg = cfg or SplitConfig()
    obs = [o for o in observations if o.entry_time is not None]
    obs.sort(key=lambda o: o.entry_time)

    diagnostics: dict = {
        "total_observations": len(obs),
        "config": cfg.as_dict(),
    }

    if len(obs) < cfg.min_train_observations + cfg.min_test_observations:
        diagnostics["error"] = (
            f"Only {len(obs)} observation(s). At least "
            f"{cfg.min_train_observations + cfg.min_test_observations} are "
            f"required for even one fold. No folds produced."
        )
        return [], diagnostics

    # Wallet holdout removes entire wallets from BOTH train and test in the
    # temporal folds; they are evaluated separately (E4).
    holdout = set(cfg.holdout_wallets)
    if holdout:
        obs = [o for o in obs if o.wallet_address not in holdout]
        diagnostics["holdout_wallets_excluded"] = sorted(holdout)
        if len(obs) < cfg.min_train_observations + cfg.min_test_observations:
            diagnostics["error"] = (
                f"After holding out {len(holdout)} wallet(s), only "
                f"{len(obs)} observation(s) remain — too few for a fold."
            )
            return [], diagnostics

    # NOTE: the embargo is NOT derived here. Deriving it once over the whole
    # dataset would let observations from after a fold's test window widen or
    # narrow that fold's barrier. Each fold derives its own below, point-in-
    # time. The dataset-wide value is recorded only for reference.
    reference_embargo, reference_rationale = derive_embargo_seconds(obs, cfg)
    diagnostics["reference_embargo_seconds"] = reference_embargo
    diagnostics["reference_embargo_rationale"] = reference_rationale
    diagnostics["embargo_derivation"] = "PER_FOLD_POINT_IN_TIME"

    # Absolute geometry when pinned; otherwise derived from the data, and
    # the caller is told that the folds are then data-dependent.
    start = cfg.span_start or obs[0].entry_time
    end = cfg.span_end or max(o.exit_time or o.entry_time for o in obs)
    diagnostics["span_start"] = start.isoformat()
    diagnostics["span_end"] = end.isoformat()
    diagnostics["geometry"] = (
        "ABSOLUTE_PINNED" if (cfg.span_start and cfg.span_end)
        else "DERIVED_FROM_DATA"
    )
    if diagnostics["geometry"] == "DERIVED_FROM_DATA":
        diagnostics["geometry_warning"] = (
            "Fold boundaries were derived from the observed data range. "
            "Adding later observations would shift them. Pin span_start and "
            "span_end to make a completed run reproducible."
        )
    span = (end - start).total_seconds()
    if span <= 0:
        diagnostics["error"] = "All observations share one timestamp."
        return [], diagnostics

    spacing = (cfg.fold_spacing or "OBSERVATION").upper()
    diagnostics["fold_spacing"] = spacing

    in_span = [o for o in obs if start <= o.entry_time <= end]

    def _fold_embargo(test_start: datetime) -> Tuple[float, str]:
        """Embargo for a fold, using only what was known before its test.

        The cutoff is the fold's own test_start: any position still open at
        that instant has an unknown holding period, and any position opened
        after it is simply the future.
        """
        return derive_embargo_seconds(obs, cfg, as_of=test_start)

    def _boundaries(
        i: int,
    ) -> Optional[Tuple[datetime, datetime, datetime, float, str]]:
        """(train_end, test_start, test_end, embargo_s, embargo_source)."""
        if spacing == "OBSERVATION":
            # Quantile boundaries over entry times: every fold gets a
            # comparable number of observations regardless of gaps.
            n = len(in_span)
            per_test = max(1, int(round(n * cfg.test_fraction)))
            test_hi = n - (cfg.n_folds - 1 - i) * per_test
            test_lo = test_hi - per_test
            if test_lo <= 0 or test_hi > n:
                return None
            t_start = in_span[test_lo].entry_time
            t_end = (
                in_span[test_hi].entry_time if test_hi < n
                else end
            )
            emb_s, emb_src = _fold_embargo(t_start)
            tr_end = t_start - timedelta(seconds=emb_s)
            if tr_end <= start:
                return None
            return tr_end, t_start, t_end, emb_s, emb_src

        test_span = span * cfg.test_fraction
        test_end_offset = span - (cfg.n_folds - 1 - i) * test_span
        test_start_offset = test_end_offset - test_span
        t_start = start + timedelta(seconds=test_start_offset)
        emb_s, emb_src = _fold_embargo(t_start)
        train_end_offset = test_start_offset - emb_s
        if train_end_offset <= 0:
            return None
        return (
            start + timedelta(seconds=train_end_offset),
            t_start,
            start + timedelta(seconds=test_end_offset),
            emb_s,
            emb_src,
        )

    folds: List[Fold] = []

    for i in range(cfg.n_folds):
        bounds = _boundaries(i)
        if bounds is None:
            continue
        train_end, test_start, test_end, embargo_seconds, embargo_source = bounds

        # Expanding-window walk forward: training grows, test rolls forward.
        train_start = start
        embargo_start = train_end
        embargo_end = test_start

        fold = Fold(
            index=i,
            train_start=train_start, train_end=train_end,
            embargo_start=embargo_start, embargo_end=embargo_end,
            test_start=test_start, test_end=test_end,
            embargo_seconds=embargo_seconds,
            embargo_source=embargo_source,
            embargo_training_cutoff=test_start,
        )

        for o in obs:
            # With a pinned span, anything outside it is not part of this
            # experiment at all.
            if o.entry_time < start or o.entry_time > end:
                continue
            known_at = o.label_known_at

            # An observation with no known outcome cannot be a training
            # label; it is purged rather than assumed.
            if known_at is None:
                if o.entry_time <= train_end:
                    fold.exclusions.append(FoldExclusion(
                        o.trade_id, PURGE_UNKNOWN_EXIT,
                        "Entered during training but its outcome is unknown, "
                        "so it cannot serve as a label.",
                    ))
                continue

            # ── TRAIN: entered and RESOLVED before the training cutoff ──
            if o.entry_time < train_end:
                if known_at <= train_end:
                    fold.train_ids.append(o.trade_id)
                else:
                    # Overlaps the boundary — its outcome was still unknown
                    # at the cutoff, so including it would leak the future.
                    fold.exclusions.append(FoldExclusion(
                        o.trade_id, PURGE_OVERLAPS_BOUNDARY,
                        f"Entered {o.entry_time.isoformat()} but resolved "
                        f"{known_at.isoformat()}, after the training cutoff "
                        f"{train_end.isoformat()}.",
                    ))
                continue

            # ── EMBARGO: too close to training to be independent ──
            if o.entry_time < test_start:
                fold.exclusions.append(FoldExclusion(
                    o.trade_id, EMBARGO_EXCLUDED,
                    f"Entered inside the embargo window "
                    f"{embargo_start.isoformat()} → {embargo_end.isoformat()}.",
                ))
                continue

            # ── TEST ──
            if test_start <= o.entry_time <= test_end:
                fold.test_ids.append(o.trade_id)

        fold.train_wallets = sorted({
            o.wallet_address for o in obs if o.trade_id in set(fold.train_ids)
        })
        fold.test_wallets = sorted({
            o.wallet_address for o in obs if o.trade_id in set(fold.test_ids)
        })

        folds.append(fold)

    diagnostics["folds_generated"] = len(folds)
    # Per-fold embargo provenance — each derived only from its own past.
    diagnostics["embargo_per_fold"] = [
        {
            "fold": f.index,
            "embargo_seconds": f.embargo_seconds,
            "embargo_source": f.embargo_source,
            "embargo_training_cutoff": (
                f.embargo_training_cutoff.isoformat()
                if f.embargo_training_cutoff else None
            ),
        }
        for f in folds
    ]
    # Kept for callers that want one headline number; it is the FIRST
    # fold's value, not a dataset-wide statistic.
    diagnostics["embargo_seconds"] = folds[0].embargo_seconds if folds else 0.0
    diagnostics["embargo_rationale"] = folds[0].embargo_source if folds else ""
    diagnostics["usable_folds"] = sum(
        1 for f in folds
        if len(f.train_ids) >= cfg.min_train_observations
        and len(f.test_ids) >= cfg.min_test_observations
    )
    return folds, diagnostics


_BASE58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def is_real_wallet_address(address: str) -> bool:
    """True if `address` could be a Solana public key.

    Test fixtures seeded into the database (`E2ETestWallet111...`) are not
    real wallets, and their trades are not real evidence. A genuine Solana
    address is base58 and decodes to exactly 32 bytes; the fixtures contain
    characters outside the base58 alphabet, so they are rejected here
    rather than silently counted as validation samples.
    """
    if not address:
        return False
    n = 0
    for ch in address:
        if ch not in _BASE58:
            return False
        n = n * 58 + _BASE58.index(ch)
    leading = len(address) - len(address.lstrip("1"))
    body = (n.bit_length() + 7) // 8
    return leading + body == 32


def split_wallets_for_holdout(
    wallets: Sequence[str], n_holdout: int = 1, seed: int = 20260816
) -> List[Tuple[List[str], List[str]]]:
    """Rotating wallet-level holdout splits (E4).

    Returns [(train_wallets, holdout_wallets), ...]. Deterministic: the
    same wallet list always yields the same rotation.
    """
    ordered = sorted(set(wallets))
    if len(ordered) <= n_holdout:
        return []

    splits = []
    for i in range(len(ordered)):
        holdout = [ordered[(i + j) % len(ordered)] for j in range(n_holdout)]
        train = [w for w in ordered if w not in holdout]
        splits.append((train, holdout))
    return splits
