"""Dataset identity and research invalidation (G2-B Gates E and F).

The previous fingerprint covered wallet address and settled-trade count.
This session proved that insufficient twice over: the partial-exit
cost-basis fix changed realised P&L on the same raw transactions without
changing how many settled trades exist, and the causal price rule changed
which opportunities are fillable. Both were invisible to that hash.

These tests are deliberately adversarial — each one mutates exactly one
thing and asserts the fingerprint or validity notices.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.services.research.dataset_identity import (
    DATASET_IDENTITY_VERSION, STALE, UNKNOWN_IDENTITY, VALID, DatasetIdentity,
    build_identity, check_validity, current_versions, observation_digest,
)

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


class Trade:
    def __init__(self, i=0, wallet="W1", token="TOK", pnl=0.1, ret=10.0,
                 entry_value=1.0, entry_price=0.001, exit_price=0.0011,
                 entry_offset=0, exit_offset=3600):
        self.entry_signature = f"sig{i}"
        self.token_address = token
        self.wallet_address = wallet
        self.entry_time = T0 + timedelta(seconds=entry_offset)
        self.exit_time = T0 + timedelta(seconds=exit_offset)
        self.hold_duration_seconds = exit_offset - entry_offset
        self.entry_amount = 100.0
        self.entry_value_sol = entry_value
        self.entry_price_sol = entry_price
        self.exit_price_sol = exit_price
        self.exit_value_sol = 1.1
        self.realized_pnl_sol = pnl
        self.return_pct = ret
        self.liquidity_at_entry = 50.0
        self.exit_count = 1


class Wallet:
    """Deterministic identity: the id is derived from the address.

    A random uuid per instance would make every fingerprint unique and the
    determinism tests meaningless.
    """

    def __init__(self, address="W1", wid=None):
        self.id = wid or uuid.uuid5(uuid.NAMESPACE_DNS, address)
        self.address = address
        self.user_id = uuid.UUID("00000000-0000-0000-0000-000000000001")


class Decision:
    def __init__(self, wallet, eligible=True, settled=10):
        self.wallet_id = str(wallet.id)
        self.provenance = "REAL"
        self.eligible = eligible
        self.settled_trade_count = settled
        self.ingestion_status = "COMPLETE"
        self.reconstruction_status = "COMPLETE"


def identity(trades=None, wallets=None, execution=None, config=None):
    wallets = wallets or [Wallet()]
    trades = trades if trades is not None else [Trade(i) for i in range(3)]
    return build_identity(
        wallets=wallets,
        decisions_by_wallet_id={w.id: Decision(w) for w in wallets},
        trades=trades,
        execution_model=execution or {"latency_seconds": 2, "slippage_bps": 100},
        research_config=config or {"seed": 1},
    )


# ── Gate E: determinism ──────────────────────────────────────────────
class TestFingerprintDeterminism:
    def test_same_observations_reproduce_the_same_fingerprint(self):
        a = identity()
        b = identity()
        assert a.fingerprint == b.fingerprint

    def test_ordering_of_equivalent_observations_does_not_matter(self):
        trades = [Trade(i) for i in range(5)]
        a = identity(trades=list(trades))
        b = identity(trades=list(reversed(trades)))
        assert a.fingerprint == b.fingerprint, (
            "reordering identical observations changed the fingerprint"
        )

    def test_wallet_ordering_does_not_matter(self):
        w = [Wallet("A"), Wallet("B")]
        a = identity(wallets=list(w))
        b = identity(wallets=list(reversed(w)))
        assert a.fingerprint == b.fingerprint

    def test_identity_records_counts(self):
        i = identity(trades=[Trade(0), Trade(1)])
        assert i.observation_count == 2
        assert i.wallet_count == 1
        assert i.identity_version == DATASET_IDENTITY_VERSION


# ── Gate E: any real change is detected ──────────────────────────────
class TestFingerprintSensitivity:
    def test_changed_realised_pnl_changes_the_fingerprint(self):
        """The exact cost-basis case the old hash could not see."""
        base = [Trade(0, pnl=0.1), Trade(1, pnl=0.2)]
        changed = [Trade(0, pnl=0.5), Trade(1, pnl=0.2)]
        assert identity(trades=base).fingerprint != \
            identity(trades=changed).fingerprint

    def test_changed_return_pct_changes_the_fingerprint(self):
        assert identity(trades=[Trade(0, ret=10.0)]).fingerprint != \
            identity(trades=[Trade(0, ret=11.0)]).fingerprint

    def test_changed_entry_price_changes_the_fingerprint(self):
        assert identity(trades=[Trade(0, entry_price=0.001)]).fingerprint != \
            identity(trades=[Trade(0, entry_price=0.002)]).fingerprint

    def test_changed_exit_price_changes_the_fingerprint(self):
        assert identity(trades=[Trade(0, exit_price=0.0011)]).fingerprint != \
            identity(trades=[Trade(0, exit_price=0.0012)]).fingerprint

    def test_changed_timestamp_changes_the_fingerprint(self):
        assert identity(trades=[Trade(0, entry_offset=0)]).fingerprint != \
            identity(trades=[Trade(0, entry_offset=60)]).fingerprint

    def test_added_observation_changes_the_fingerprint(self):
        assert identity(trades=[Trade(0)]).fingerprint != \
            identity(trades=[Trade(0), Trade(1)]).fingerprint

    def test_removed_observation_changes_the_fingerprint(self):
        assert identity(trades=[Trade(0), Trade(1)]).fingerprint != \
            identity(trades=[Trade(0)]).fingerprint

    def test_same_count_different_values_changes_the_fingerprint(self):
        """Settled-count parity is exactly what the old hash relied on."""
        a = identity(trades=[Trade(0, pnl=1.0), Trade(1, pnl=1.0)])
        b = identity(trades=[Trade(0, pnl=2.0), Trade(1, pnl=0.0)])
        assert a.fingerprint != b.fingerprint

    def test_different_wallet_changes_the_fingerprint(self):
        assert identity(wallets=[Wallet("A")]).fingerprint != \
            identity(wallets=[Wallet("B")]).fingerprint

    def test_execution_assumptions_change_the_fingerprint(self):
        assert identity(execution={"latency_seconds": 2}).fingerprint != \
            identity(execution={"latency_seconds": 5}).fingerprint

    def test_research_config_changes_the_fingerprint(self):
        assert identity(config={"seed": 1}).fingerprint != \
            identity(config={"seed": 2}).fingerprint

    def test_unrelated_attribute_does_not_change_the_fingerprint(self):
        """Adding a label must not invalidate every experiment."""
        t = Trade(0)
        a = identity(trades=[t])
        t.some_new_unrelated_column = "hello"
        b = identity(trades=[t])
        assert a.fingerprint == b.fingerprint

    def test_float_noise_below_tolerance_does_not_change_it(self):
        a = identity(trades=[Trade(0, pnl=0.1)])
        b = identity(trades=[Trade(0, pnl=0.1 + 1e-15)])
        assert a.fingerprint == b.fingerprint

    def test_observation_digest_covers_the_consumed_fields(self):
        d = observation_digest(Trade(0))
        for key in ("signature", "entry_time", "exit_time", "entry_value_sol",
                    "entry_price_sol", "exit_price_sol", "realized_pnl_sol",
                    "return_pct"):
            assert key in d


# ── Gate F: validity ─────────────────────────────────────────────────
class TestResearchInvalidation:
    def _stored(self, **overrides):
        base = identity().comparable_key()
        base.update(overrides)
        return base

    def test_same_dataset_and_versions_is_valid(self):
        current = identity()
        report = check_validity(current.comparable_key(), current)
        assert report.status == VALID
        assert report.is_valid
        assert report.reasons == []

    def test_dataset_observation_change_is_stale(self):
        current = identity(trades=[Trade(0, pnl=9.9)])
        report = check_validity(self._stored(), current)
        assert report.status == STALE
        assert any(r["field"] == "fingerprint" for r in report.reasons)

    def test_reconstruction_version_change_is_stale(self):
        current = identity()
        report = check_validity(
            self._stored(reconstruction_version="reconstruction_v1"), current
        )
        assert report.status == STALE
        r = next(r for r in report.reasons
                 if r["field"] == "reconstruction_version")
        assert "realised P&L" in r["reason"]

    def test_price_series_version_change_is_stale(self):
        current = identity()
        report = check_validity(
            self._stored(price_series_version="price_series_v1"), current
        )
        assert report.status == STALE
        assert any(r["field"] == "price_series_version" for r in report.reasons)

    def test_strategy_version_change_is_stale(self):
        current = identity()
        report = check_validity(
            self._stored(strategy_version="strategy_v4"), current
        )
        assert report.status == STALE
        assert any(r["field"] == "strategy_version" for r in report.reasons)

    def test_scoring_version_change_is_stale(self):
        current = identity()
        report = check_validity(
            self._stored(scoring_version="wallet_intelligence_v3"), current
        )
        assert report.status == STALE

    def test_risk_version_change_is_stale(self):
        current = identity()
        report = check_validity(self._stored(risk_version="risk_v0"), current)
        assert report.status == STALE

    def test_execution_assumption_change_is_stale(self):
        current = identity()
        report = check_validity(
            self._stored(execution_model={"latency_seconds": 999}), current
        )
        assert report.status == STALE
        assert any(r["field"] == "execution_model" for r in report.reasons)

    def test_research_config_change_is_stale(self):
        current = identity()
        report = check_validity(
            self._stored(research_config={"seed": 99}), current
        )
        assert report.status == STALE

    def test_identity_scheme_change_is_stale(self):
        current = identity()
        report = check_validity(
            self._stored(identity_version="dataset_identity_v0"), current
        )
        assert report.status == STALE

    def test_missing_identity_is_unknown_not_valid(self):
        """A pre-identity result cannot be asserted current."""
        report = check_validity(None, identity())
        assert report.status == UNKNOWN_IDENTITY
        assert not report.is_valid

    def test_every_reason_explains_itself(self):
        current = identity()
        report = check_validity(
            self._stored(
                strategy_version="x", risk_version="y",
                execution_model={"latency_seconds": 1},
            ),
            current,
        )
        assert len(report.reasons) >= 3
        for r in report.reasons:
            assert r["reason"]
            assert "was" in r and "now" in r

    def test_multiple_changes_are_all_reported(self):
        current = identity()
        report = check_validity(
            self._stored(scoring_version="a", risk_version="b"), current
        )
        fields = {r["field"] for r in report.reasons}
        assert {"scoring_version", "risk_version"} <= fields


# ── Versions are read live, not copied ───────────────────────────────
class TestVersionSourcing:
    def test_versions_come_from_their_own_modules(self):
        from app.services.intelligence.price_series import PRICE_SERIES_VERSION
        from app.services.intelligence.wallet_analyzer import (
            RECONSTRUCTION_VERSION,
        )
        from app.services.strategy.runtime import STRATEGY_VERSION

        v = current_versions()
        assert v["price_series_version"] == PRICE_SERIES_VERSION
        assert v["reconstruction_version"] == RECONSTRUCTION_VERSION
        assert v["strategy_version"] == STRATEGY_VERSION

    def test_reconstruction_version_reflects_the_cost_basis_change(self):
        from app.services.intelligence.wallet_analyzer import (
            RECONSTRUCTION_VERSION,
        )
        assert RECONSTRUCTION_VERSION != "reconstruction_v1"

    def test_price_version_reflects_the_causality_change(self):
        from app.services.intelligence.price_series import PRICE_SERIES_VERSION
        assert PRICE_SERIES_VERSION != "price_series_v1"

    def test_identity_carries_every_version(self):
        i = identity()
        for key in ("reconstruction_version", "price_series_version",
                    "intelligence_version", "strategy_version",
                    "scoring_version", "risk_version"):
            assert getattr(i, key)
