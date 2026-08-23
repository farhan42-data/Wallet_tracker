"""Bounded live-experiment target selection (Gate H, Blocker 2).

Gate H must subscribe exactly one wallet. Normal operation subscribes
every MONITORING wallet — seventeen today, fourteen of them FIXTURE or
synthetic. Deactivating sixteen rows in Supabase to run an experiment
would mutate production configuration and have to be undone; this
restricts the listener instead, and mutates nothing.

The dangerous failure is silent widening: any ambiguity must refuse the
run rather than fall back to subscribing everything.

No real wallet address appears here. Addresses are generated.
"""

from __future__ import annotations

import uuid

import pytest

from app.services.runtime.experiment import (
    ExperimentTargetError,
    WalletCandidate,
    configured_targets,
    experiment_requested,
    is_valid_solana_address,
    resolve_targets,
)

_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def address(seed: bytes = None) -> str:
    """A structurally valid base58 address decoding to 32 bytes."""
    raw = seed or (uuid.uuid4().bytes + uuid.uuid4().bytes)
    n = int.from_bytes(raw, "big")
    out = ""
    while n:
        n, rem = divmod(n, 58)
        out = _B58[rem] + out
    for byte in raw:
        if byte:
            break
        out = "1" + out
    return out


def real(addr):
    return WalletCandidate(addr, "REAL", True, "MONITORING")


@pytest.fixture
def no_experiment(monkeypatch):
    from app.core import config

    monkeypatch.setattr(config.settings, "LIVE_EXPERIMENT_WALLETS", None,
                        raising=False)
    monkeypatch.setattr(config.settings, "LIVE_EXPERIMENT_ALLOW_MULTIPLE", False,
                        raising=False)


@pytest.fixture
def set_targets(monkeypatch):
    from app.core import config

    def _set(value, allow_multiple=False):
        monkeypatch.setattr(config.settings, "LIVE_EXPERIMENT_WALLETS", value,
                            raising=False)
        monkeypatch.setattr(config.settings, "LIVE_EXPERIMENT_ALLOW_MULTIPLE",
                            allow_multiple, raising=False)
    return _set


class TestDefaultBehaviourIsUnchanged:
    """The most important property: production must not inherit this."""

    def test_no_target_means_no_experiment(self, no_experiment):
        assert configured_targets() == []
        assert experiment_requested() is False

    def test_the_shipped_default_is_unset(self):
        """A checked-in default would silently restrict production."""
        from app.core.config import Settings

        assert Settings.model_fields["LIVE_EXPERIMENT_WALLETS"].default is None
        assert Settings.model_fields["LIVE_EXPERIMENT_ALLOW_MULTIPLE"].default is False

    def test_resolve_refuses_when_no_experiment_is_configured(self, no_experiment):
        """Callers must check `experiment_requested()` first."""
        with pytest.raises(ExperimentTargetError):
            resolve_targets([real(address())])

    def test_empty_and_whitespace_are_not_a_target(self, set_targets):
        for value in ("", "   ", ",", " , "):
            set_targets(value)
            assert experiment_requested() is False


class TestExactlyOneTarget:
    def test_one_real_target_resolves(self, set_targets):
        addr = address()
        set_targets(addr)
        assert resolve_targets([real(addr), real(address())]) == [addr]

    def test_two_targets_are_refused_by_default(self, set_targets):
        a, b = address(), address()
        set_targets(f"{a},{b}")
        with pytest.raises(ExperimentTargetError) as caught:
            resolve_targets([real(a), real(b)])
        assert "exactly one" in str(caught.value)

    def test_two_targets_require_an_explicit_override(self, set_targets):
        a, b = address(), address()
        set_targets(f"{a},{b}", allow_multiple=True)
        assert sorted(resolve_targets([real(a), real(b)])) == sorted([a, b])

    def test_only_the_named_wallet_is_returned(self, set_targets):
        """The whole point: sixteen others must not come along."""
        target = address()
        others = [real(address()) for _ in range(16)]
        set_targets(target)
        assert resolve_targets([real(target), *others]) == [target]


class TestFailClosed:
    """Every rejection refuses the run. None falls back to 'everything'."""

    def test_a_malformed_address_is_refused(self, set_targets):
        for bad in ("not-an-address", "0OIl" * 10, "short", "!" * 40):
            set_targets(bad)
            with pytest.raises(ExperimentTargetError):
                resolve_targets([real(address())])

    def test_an_untracked_address_is_refused(self, set_targets):
        set_targets(address())
        with pytest.raises(ExperimentTargetError) as caught:
            resolve_targets([real(address())])
        assert "not a tracked wallet" in str(caught.value)

    def test_an_inactive_target_is_refused(self, set_targets):
        addr = address()
        set_targets(addr)
        with pytest.raises(ExperimentTargetError) as caught:
            resolve_targets([WalletCandidate(addr, "REAL", False, "MONITORING")])
        assert "not active" in str(caught.value)

    def test_a_non_monitoring_target_is_refused(self, set_targets):
        addr = address()
        set_targets(addr)
        with pytest.raises(ExperimentTargetError) as caught:
            resolve_targets([WalletCandidate(addr, "REAL", True, "DISABLED")])
        assert "not MONITORING" in str(caught.value)

    @pytest.mark.parametrize("wallet_type", ["FIXTURE", "SYNTHETIC"])
    def test_a_non_real_target_is_refused(self, set_targets, wallet_type):
        """A fixture cannot supply the evidence this experiment exists for."""
        addr = address()
        set_targets(addr)
        with pytest.raises(ExperimentTargetError) as caught:
            resolve_targets([WalletCandidate(addr, wallet_type, True, "MONITORING")])
        assert "REAL" in str(caught.value)

    def test_an_untyped_but_valid_address_is_classified_structurally(
        self, set_targets
    ):
        """`wallet_type=None` is not itself disqualifying.

        Provenance classifies by address STRUCTURE, never by a stored
        label — that rule predates this module and is not changed here.
        A valid address with no label is REAL and therefore eligible.
        """
        addr = address()
        set_targets(addr)
        assert resolve_targets([WalletCandidate(addr, None, True, "MONITORING")]) == [addr]

    def test_an_untyped_synthetic_address_is_still_refused(self, set_targets):
        """The real production case.

        The two untyped MONITORING wallets carry addresses that are not
        decodable base58, so the address check refuses them before
        provenance is consulted at all.
        """
        set_targets("Activity" + "1" * 32)          # invalid base58 shape
        with pytest.raises(ExperimentTargetError) as caught:
            resolve_targets([WalletCandidate("Activity" + "1" * 32, None,
                                             True, "MONITORING")])
        assert "valid Solana address" in str(caught.value)

    def test_a_real_target_is_eligible(self, set_targets):
        addr = address()
        set_targets(addr)
        assert resolve_targets([real(addr)]) == [addr]

    def test_no_rejection_ever_returns_a_wider_set(self, set_targets):
        """The failure mode this module exists to prevent."""
        addr = address()
        others = [real(address()) for _ in range(5)]
        set_targets(addr)
        with pytest.raises(ExperimentTargetError):
            resolve_targets(others)          # target absent


class TestAddressValidation:
    def test_generated_addresses_are_valid(self):
        for _ in range(20):
            assert is_valid_solana_address(address())

    @pytest.mark.parametrize("bad", [
        "", "short", "0" * 44, "O" * 44, "I" * 44, "l" * 44,
        "x" * 45, "!" * 40, None,
    ])
    def test_invalid_addresses_are_rejected(self, bad):
        assert not is_valid_solana_address(bad)


class TestManagerIntegration:
    def test_sync_applies_the_restriction(self):
        """Structural: the filter sits in the subscription path."""
        import inspect

        from app.services.runtime.manager import RuntimeServiceManager

        source = inspect.getsource(RuntimeServiceManager.sync_subscriptions)
        assert "experiment.experiment_requested()" in source
        assert "experiment.resolve_targets" in source
        # And the restriction must apply before subscribing.
        assert source.index("resolve_targets") < source.index("subscribe_wallet")
