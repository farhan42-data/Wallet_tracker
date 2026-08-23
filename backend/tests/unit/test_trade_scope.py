"""Trade scope — what this product copies, and what it only observes.

`classify_parsed` calls anything with SOL on one side and an SPL token on
the other a BUY, so a source wallet rotating into USDC or staking through
an LST produced a copy signal indistinguishable from a meme-coin entry.
On a ~1 SOL book that spends real capital on positions the product was
never meant to hold.
"""

from __future__ import annotations

import pytest

from app.services.tokens import scope


class TestKnownNonMemeAssetsAreOutOfScope:
    @pytest.mark.parametrize("mint,symbol", sorted(scope.STABLECOINS.items()))
    def test_stablecoins(self, mint, symbol):
        allowed, code, detail = scope.in_scope(mint)
        assert allowed is False
        assert code == scope.REASON_STABLECOIN
        assert symbol in detail

    @pytest.mark.parametrize("mint,symbol", sorted(scope.LIQUID_STAKING.items()))
    def test_liquid_staking_tokens(self, mint, symbol):
        allowed, code, _ = scope.in_scope(mint)
        assert allowed is False
        assert code == scope.REASON_LIQUID_STAKING

    @pytest.mark.parametrize("mint,symbol", sorted(scope.WRAPPED_MAJORS.items()))
    def test_wrapped_majors(self, mint, symbol):
        allowed, code, _ = scope.in_scope(mint)
        assert allowed is False
        assert code == scope.REASON_WRAPPED_MAJOR

    def test_sol_itself_is_not_a_copyable_position(self):
        allowed, code, _ = scope.in_scope(scope.SOL_MINT)
        assert allowed is False
        assert code == scope.REASON_NOT_A_TOKEN

    def test_a_missing_token_address_is_refused_not_allowed(self):
        """Fail closed. An unknown input is not an approval."""
        for missing in (None, ""):
            allowed, code, _ = scope.in_scope(missing)
            assert allowed is False
            assert code == scope.REASON_NOT_A_TOKEN


class TestUnknownTokensAreInScope:
    """The deliberate asymmetry, asserted so it cannot drift silently."""

    def test_an_arbitrary_mint_is_allowed(self):
        allowed, code, detail = scope.in_scope(
            "7GCihgDB8fe6KNjn2MYtkzZcRjQy3t9GHdC8uHYmW2hr"
        )
        assert allowed is True
        assert code is None and detail is None

    def test_allowed_means_not_known_to_be_out_of_scope(self):
        """Not "confirmed meme coin" — the docstring's claim, tested.

        There is no structural test for meme-ness; anyone can mint an SPL
        token. Over-inclusion is the chosen failure mode because sizing
        and risk still bound it, whereas a guessing heuristic would drop
        real trades for reasons no one could audit.
        """
        made_up = "MemeCoin1111111111111111111111111111111111"
        assert scope.in_scope(made_up)[0] is True
        # And the module refuses to invent a name for it.
        assert scope.describe(made_up) == "MemeCoin…"

    def test_describe_never_fabricates_a_symbol(self):
        usdc = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
        assert scope.describe(usdc) == "USDC"
        unknown = "Zx9111111111111111111111111111111111111111"
        assert scope.describe(unknown).endswith("…")
        assert "USDC" not in scope.describe(unknown)


class TestReasonCodesAreStable:
    """These strings are persisted in decision reasons."""

    def test_codes_are_the_expected_literals(self):
        assert scope.REASON_STABLECOIN == "OUT_OF_SCOPE_STABLECOIN"
        assert scope.REASON_LIQUID_STAKING == "OUT_OF_SCOPE_LIQUID_STAKING"
        assert scope.REASON_WRAPPED_MAJOR == "OUT_OF_SCOPE_WRAPPED_MAJOR"
        assert scope.REASON_NOT_A_TOKEN == "OUT_OF_SCOPE_NO_TOKEN"

    def test_every_out_of_scope_mint_resolves_to_a_group(self):
        for mint in scope.OUT_OF_SCOPE:
            allowed, code, detail = scope.in_scope(mint)
            assert allowed is False
            assert code is not None and detail


class TestScopeGatesEntriesOnly:
    """An exit must never be blocked by scope.

    If a position is open we close it when the source sells, whatever the
    deny list says now. Otherwise adding a mint to the list — or holding
    a token that later becomes out of scope — would strand inventory the
    system could not exit, which is strictly worse than having entered it.
    """

    def test_the_scope_gate_is_only_on_the_buy_path(self):
        import inspect

        from app.services.pipeline import live

        sell_source = inspect.getsource(live._handle_source_sell)
        assert "in_scope" not in sell_source, (
            "the sell path consults trade scope; an out-of-scope token "
            "would become impossible to exit"
        )

        buy_source = inspect.getsource(live._handle_source_buy)
        assert "in_scope" in buy_source, (
            "the buy path does not consult trade scope, so any SOL->SPL "
            "swap is copyable"
        )

    def test_the_gate_runs_before_sizing_and_execution(self):
        """Out of scope must stop the run before capital is committed."""
        import inspect

        from app.services.pipeline import live

        source = inspect.getsource(live._handle_source_buy)
        gate = source.index("in_scope(result.token_address)")
        # CALL sites, not bare names. `_handle_source_buy` imports
        # `persist_trade_intent` in a block at the top of the function, so
        # matching the name alone finds the import and compares against a
        # position that says nothing about execution order — the same
        # mistake that let a nudge-ordering mutation survive earlier.
        for later in (
            "persist_trade_intent(", "submit_entry(", "portfolio_state(",
        ):
            assert source.index(later) > gate, (
                f"{later!r} is reachable before the trade-scope gate"
            )

    def test_the_source_event_is_still_recorded(self):
        """Observed-but-not-copied must remain visible in the feed.

        A rotation into USDC that left no Signal would read as the system
        having missed the event entirely, which is the opposite of what
        the dashboard is for.
        """
        import inspect

        from app.services.pipeline import live

        source = inspect.getsource(live._handle_source_buy)
        assert source.index("create_signal") < source.index(
            "in_scope(result.token_address)"
        ), "the scope gate runs before the Signal is created, hiding the event"


class TestScopeSkipRecordsAnHonestReason:
    def test_it_does_not_invent_a_strategy_verdict(self):
        """The rejection cause must be scope, not a fabricated low score."""
        from app.services.pipeline.live import _scope_skip_decision

        d = _scope_skip_decision(scope.REASON_STABLECOIN, "USDC is a stablecoin")

        assert d.outcome == "SKIP"
        assert d.copy_score is None, (
            "a copy score was recorded for a trade the strategy never scored"
        )
        assert any("OUT_OF_SCOPE" in r for r in d.reasons)

    def test_it_does_not_claim_risk_approved(self):
        """Risk never ran; recording an approval would falsify the audit."""
        from app.services.pipeline.live import _scope_skip_decision

        d = _scope_skip_decision(scope.REASON_STABLECOIN, "USDC is a stablecoin")
        assert d.risk_approved is False
        assert any("not evaluated" in r.lower() for r in d.risk_reasons)

    def test_no_sizing_record_is_produced(self):
        """Sizing never ran either, so its columns must stay NULL."""
        from app.services.pipeline.live import _scope_skip_decision
        from app.services.strategy.persistence import _sizing_columns

        d = _scope_skip_decision(scope.REASON_STABLECOIN, "USDC is a stablecoin")
        assert d.sizing is None
        assert _sizing_columns(d) == {}
