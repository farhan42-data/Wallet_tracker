"""Monitoring must not be conditional on historical analysis succeeding.

THE DEFECT THIS LOCKS OUT

Both ingestion paths used to read:

    wallet.status = (
        WalletStatus.MONITORING if analysis.trades_reconstructed
        else WalletStatus.DISABLED
    )

`sync_subscriptions` only ever subscribes `status == MONITORING`, so a
wallet whose stored history produced no reconstructable trade was never
watched again — the user added it, the system accepted it, and then
silently declined to monitor it. Reproduced in production:
`9WzDXwBbmkg8…` holds 299 stored transactions, reconstructed 0 trades,
and sat DISABLED.

Reconstruction returning zero says nothing about whether the wallet will
trade NEXT. Whether a wallet can be SCORED is a separate question,
answered separately by `analysis_status()` on its own state axis.

Two layers, deliberately:

  * behavioural — `status_after_ingestion` returns MONITORING for zero
    trades, which is the fact that matters;
  * structural — neither ingestion path may re-introduce its own
    inline conditional, because two definitions is how they drift apart
    again.
"""

from __future__ import annotations

import os
import re

import pytest

from app.models.wallet import WalletStatus
from app.services.wallets.status import (
    ANALYSIS_INSUFFICIENT_HISTORY,
    ANALYSIS_NOT_ANALYSED,
    ANALYSIS_QUALIFIED,
    analysis_note,
    analysis_status,
    status_after_ingestion,
)

#: Every path that decides a wallet's status once ingestion finishes.
INGESTION_PATHS = (
    "app/services/ingestion/worker.py",
    "app/services/worker/jobs.py",
)


def _source(relative_path: str) -> str:
    root = os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__)
    )))
    with open(os.path.join(root, relative_path), "r", encoding="utf-8") as fh:
        return fh.read()


class TestMonitoringIsNotAnAnalysisVerdict:
    """A wallet is watched because it was added, not because it scored."""

    @pytest.mark.parametrize("trades_reconstructed", [0, 1, 42, 999])
    def test_status_is_always_monitoring(self, trades_reconstructed):
        assert (
            status_after_ingestion(trades_reconstructed)
            is WalletStatus.MONITORING
        )

    def test_zero_trades_still_monitors(self):
        """The exact production case: history exists, no trades from it."""
        assert status_after_ingestion(0) is WalletStatus.MONITORING

    def test_zero_trades_is_never_disabled(self):
        """DISABLED means the user stopped tracking, not 'unscorable'."""
        assert status_after_ingestion(0) is not WalletStatus.DISABLED


class TestTheAnalysisOutcomeIsStillRecorded:
    """Decoupling must not DISCARD the analysis result, only relocate it."""

    def test_note_reports_a_successful_reconstruction(self):
        note = analysis_note(7)
        assert "7 trade(s) reconstructed" in note
        assert "MONITORING" in note

    def test_note_explains_a_zero_reconstruction_without_implying_failure(
        self,
    ):
        note = analysis_note(0)
        # Says what is true: watched, but not yet scorable.
        assert "no trades could be reconstructed" in note
        assert "MONITORING regardless" in note
        assert "WATCH" in note

    def test_scorability_remains_a_separate_axis(self):
        """`analysis_status` is where 'can we score it' still lives."""
        assert analysis_status(None, False) == ANALYSIS_NOT_ANALYSED
        assert analysis_status(0, False) == ANALYSIS_INSUFFICIENT_HISTORY
        assert analysis_status(14, True) == ANALYSIS_INSUFFICIENT_HISTORY
        assert analysis_status(15, True) == ANALYSIS_QUALIFIED


class TestNoIngestionPathReintroducesItsOwnRule:
    """Structural backstop: one definition, shared by both writers."""

    @pytest.mark.parametrize("module_path", INGESTION_PATHS)
    def test_path_delegates_to_the_shared_rule(self, module_path):
        src = _source(module_path)
        assert "status_after_ingestion(" in src, (
            f"{module_path} must set wallet.status through the shared "
            f"`status_after_ingestion` rule so both ingestion paths "
            f"cannot disagree about when a wallet is monitored."
        )

    @pytest.mark.parametrize("module_path", INGESTION_PATHS)
    def test_path_has_no_inline_monitoring_conditional(self, module_path):
        """Catches the exact expression that caused the defect.

        Matched on FORM rather than on a fixed string: any conditional
        choosing MONITORING against another status inside these modules
        is a second definition, whatever it is spelled.
        """
        src = _source(module_path)
        offenders = re.findall(
            r"WalletStatus\.MONITORING\s+if\s+[^\n]+", src
        )
        assert not offenders, (
            f"{module_path} decides monitoring inline: {offenders}. "
            f"Monitoring eligibility has ONE definition, in "
            f"`services/wallets/status.status_after_ingestion`."
        )
